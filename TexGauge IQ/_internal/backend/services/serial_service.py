"""
TexGauge IQ - Serial Scale Service
===================================
Professional serial communication service for industrial scales.
Handles auto-detection, connection, reconnection, data parsing,
and robust error recovery for all RS232-compatible scales.
"""

import asyncio
import os
import platform
import re
import sys
import time
import traceback
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from backend.config import config
from backend.models.schemas import (
    PortInfo,
    ScaleStatus,
    WeightReading,
    TareResponse,
    ScaleCommandResponse,
)
from backend.utils.logger import get_logger

logger = get_logger("serial_service")

# Standard baud rates for industrial scales
BAUD_RATES = [1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200]
SUPPORTED_PARITIES = ["N", "E", "O"]
SUPPORTED_STOP_BITS = [1, 2]

# Parity value mapping for pyserial compatibility
PARITY_MAP = {
    "N": "N",
    "none": "N",
    "None": "N",
    "NONE": "N",
    "E": "E",
    "even": "E",
    "Even": "E",
    "EVEN": "E",
    "O": "O",
    "odd": "O",
    "Odd": "O",
    "ODD": "O",
    "M": "M",
    "mark": "M",
    "Mark": "M",
    "MARK": "M",
    "S": "S",
    "space": "S",
    "Space": "S",
    "SPACE": "S",
}

# Standard serial configurations to try
SERIAL_CONFIGS = [
    {"baudrate": 9600, "bytesize": 8, "stopbits": 1, "parity": "N"},
    {"baudrate": 4800, "bytesize": 8, "stopbits": 1, "parity": "N"},
    {"baudrate": 19200, "bytesize": 8, "stopbits": 1, "parity": "N"},
    {"baudrate": 38400, "bytesize": 8, "stopbits": 1, "parity": "N"},
    {"baudrate": 57600, "bytesize": 8, "stopbits": 1, "parity": "N"},
    {"baudrate": 115200, "bytesize": 8, "stopbits": 1, "parity": "N"},
    {"baudrate": 9600, "bytesize": 7, "stopbits": 1, "parity": "E"},
    {"baudrate": 9600, "bytesize": 7, "stopbits": 1, "parity": "O"},
]

# Query command sent to prompt request-response scales to transmit data.
# Many RS232 scales only send weight data when they receive a query character
# (e.g. 'W' for weight, 'P' for print, ENQ (0x05), or CR/LF).
PROBE_QUERIES = [
    b"\r\n",       # Many scales respond to a simple CR+LF
    b"W\r\n",      # Common "weight request" command
    b"P\r\n",      # Common "print request" command
    b"\x05",       # ENQ (enquiry) character
    b"SI\r\n",     # Some Mettler/A&D scales
    b"Q\r\n",      # Some Ohaus scales
]

# Weight patterns for various scale brands
WEIGHT_PATTERNS = [
    # Generic: any number with optional decimal
    re.compile(r"(-?\d+\.?\d*)\s*(g|kg|oz|lb)?"),
    # A&D format: ST,GS,+123.45g
    re.compile(r"[A-Z]{2},[A-Z]{2},[+-]?(\d+\.?\d*)"),
    # Ohaus format: 123.45 g
    re.compile(r"(\d+\.\d+)\s*g"),
    # CAS format: WT+123.45g
    re.compile(r"WT[+-]?(\d+\.?\d*)"),
    # Mettler Toledo format: S 123.45 g
    re.compile(r"[S]\s+(\d+\.?\d*)"),
    # Shimadzu format: 123.45g
    re.compile(r"(\d+\.\d+)g"),
]


class SerialScaleService:
    """
    Professional serial scale service with auto-detection,
    reconnection, error recovery, and multi-brand support.
    """

    def __init__(self):
        self._serial = None
        self._reader_task: Optional[asyncio.Task] = None
        self._reconnect_task: Optional[asyncio.Task] = None
        self._heartbeat_task: Optional[asyncio.Task] = None
        self._weight_callbacks: List[Callable] = []
        self._status_callbacks: List[Callable] = []

        # State
        self._connected = False
        self._reading = False
        self._port: Optional[str] = None
        self._baud_rate: Optional[int] = None
        self._brand: str = "generic"
        self._start_time: float = 0.0
        self._packets_received: int = 0
        self._packets_lost: int = 0
        self._reconnect_count: int = 0
        self._last_error: Optional[str] = None
        self._last_weight: float = 0.0
        self._last_stable: bool = False
        self._errors: List[str] = []
        self._lock = asyncio.Lock()
        self._running = False
        self._tare_offset: float = 0.0
        self._last_scan_results: List[Dict[str, Any]] = []
        self._last_diagnostic_report: Dict[str, Any] = {}

        # Log the serial library version and environment on startup
        self._log_startup_info()

        logger.info("SerialScaleService initialized")

    def _log_startup_info(self) -> None:
        """Log pyserial version, environment info, and initial comports() output at startup."""
        try:
            import serial
            logger.info(f"PySerial version: {serial.__version__}")
        except Exception:
            logger.info("PySerial: not available")

        try:
            import serial.tools.list_ports as list_ports
            com_ports = list(list_ports.comports())
            if com_ports:
                port_details = "; ".join(
                    f"{p.device} ({p.description})" for p in com_ports
                )
                logger.info(f"COM ports detected at startup: [{port_details}]")
            else:
                logger.warning(
                    "pyserial's list_ports.comports() returned 0 ports. "
                    "This is expected for onboard/legacy RS232 ports not surfaced by Windows "
                    "as USB-style serial devices. The manual COM scan (COM1-COM256) will be "
                    "used as fallback."
                )
        except ImportError:
            logger.info("serial.tools.list_ports not available")
        except Exception as exc:
            logger.warning(f"Error enumerating COM ports at startup: {exc}")

    # ==================== PORT DETECTION ====================

    def _build_port_profile(
        self,
        port: str,
        *,
        description: str = "",
        manufacturer: str = "",
        vid: Optional[int] = None,
        pid: Optional[int] = None,
        hwid: str = "",
        driver: str = "",
        status: str = "unknown",
        availability: str = "unknown",
        suggested_action: str = "",
        details: Optional[Dict[str, Any]] = None,
    ) -> PortInfo:
        """Create a normalized port descriptor with detailed metadata."""
        vid_value = f"{vid:04X}" if isinstance(vid, int) else ""
        pid_value = f"{pid:04X}" if isinstance(pid, int) else ""
        if not driver:
            driver = self._infer_driver(description, manufacturer, hwid)
        if not description:
            description = driver or "Serial device"
        if not manufacturer and driver:
            manufacturer = driver
        return PortInfo(
            port=port,
            description=description,
            manufacturer=manufacturer,
            vid=vid_value,
            pid=pid_value,
            busy=status.lower() in {"busy", "in-use", "locked"},
            connected=status.lower() in {"available", "compatible", "connected"},
            device_name=description or port,
            hardware_id=hwid,
            driver=driver,
            status=status,
            availability=availability,
            suggested_action=suggested_action,
            details=details or {},
        )

    def _infer_driver(self, description: str, manufacturer: str, hwid: str) -> str:
        """Infer a likely driver family from the port metadata."""
        haystack = " ".join([description, manufacturer, hwid]).lower()
        if "ftdi" in haystack:
            return "FTDI"
        if "prolific" in haystack or "pl2303" in haystack:
            return "Prolific"
        if "ch340" in haystack:
            return "CH340"
        if "cp210" in haystack:
            return "CP210x"
        if "usb serial" in haystack or "serial" in haystack:
            return "USB Serial"
        return "Unknown"

    async def scan_ports(self) -> List[PortInfo]:
        """Scan available COM ports and collect detailed metadata."""
        ports: List[PortInfo] = []
        try:
            import serial.tools.list_ports as list_ports

            com_ports = list(list_ports.comports())
            # Log actual comports() output so empty results are diagnosable
            if com_ports:
                port_details = "; ".join(
                    f"{p.device} ({p.description})" for p in com_ports
                )
                logger.info(f"list_ports.comports() returned: [{port_details}]")
            else:
                logger.warning(
                    "pyserial's list_ports.comports() returned 0 ports. "
                    "This can happen with onboard/legacy RS232 ports that Windows does not "
                    "enumerate as USB-style serial devices. Falling back to manual COM scan."
                )

            for port in com_ports:
                port_info = self._build_port_profile(
                    port.device,
                    description=port.description or "",
                    manufacturer=port.manufacturer or "",
                    vid=port.vid,
                    pid=port.pid,
                    hwid=port.hwid or "",
                    status="available",
                    availability="available",
                    suggested_action="",
                )
                ports.append(port_info)
                logger.debug(f"Detected port: {port.device} - {port.description}")

            if not ports:
                logger.info("No ports via list_ports; triggering manual COM scan.")
                ports = await self._manual_com_scan()

        except ImportError:
            logger.warning("pyserial not installed, using manual COM scan")
            ports = await self._manual_com_scan()
        except Exception as exc:
            self._log_connection_failure(
                "Port scan failure",
                port=None,
                baud_rate=None,
                parity=None,
                stop_bits=None,
                driver=None,
                error=exc,
                suggested_fix="Verify the serial package is available and the system can enumerate COM ports.",
            )
            ports = await self._manual_com_scan()

        self._last_scan_results = [port.dict() for port in ports]
        return ports

    async def _manual_com_scan(self) -> List[PortInfo]:
        """
        Manual COM port scan used when pyserial cannot list devices.

        Opens COM1-COM256 one at a time. Each open attempt is wrapped in
        asyncio.to_thread to avoid blocking the event loop for 256 * 0.2s
        = ~51s of sequential blocking I/O.
        """
        import serial

        ports: List[PortInfo] = []
        for i in range(1, 257):
            port_name = f"COM{i}"
            try:

                def _try_open(port: str, timeout: float = 0.2) -> bool:
                    """Synchronously attempt to open and close a COM port."""
                    try:
                        s = serial.Serial(port, timeout=timeout)
                        s.close()
                        return True
                    except (serial.SerialException, OSError):
                        return False

                opened = await asyncio.to_thread(_try_open, port_name, 0.2)
                if opened:
                    ports.append(
                        self._build_port_profile(
                            port_name,
                            status="available",
                            availability="available",
                            suggested_action="",
                        )
                    )
                    logger.info(f"Found port via manual scan: {port_name}")
                else:
                    ports.append(
                        self._build_port_profile(
                            port_name,
                            status="unavailable",
                            availability="unknown",
                            suggested_action="Connect the device or check the driver installation.",
                        )
                    )
            except Exception:
                ports.append(
                    self._build_port_profile(
                        port_name,
                        status="unavailable",
                        availability="unknown",
                        suggested_action="Connect the device or check the driver installation.",
                    )
                )
        return ports

    async def auto_detect_port(self) -> Optional[str]:
        """Automatically detect a compatible scale across all ports."""
        scan_result = await self._probe_all_ports()
        self._last_scan_results = scan_result.get("ports", [])
        candidates = scan_result.get("candidates", [])
        if candidates:
            best_candidate = candidates[0]
            logger.info(
                f"Auto-detected scale on {best_candidate['port']} at {best_candidate['baud_rate']} baud"
            )
            return best_candidate["port"]

        # Distinguish failure cases for better diagnostics
        # Check how many ports were probed vs how many were busy
        all_ports = scan_result.get("ports", [])
        ports_probed = sum(1 for p in all_ports if not p.get("busy"))
        ports_busy = sum(1 for p in all_ports if p.get("busy"))
        ports_total = len(all_ports)

        if ports_total == 0:
            logger.warning(
                "No COM ports detected on the system at all (zero ports from comports + manual scan). "
                "This is likely a driver/BIOS issue or the system has no RS232 hardware."
            )
        elif ports_busy == ports_total and ports_total > 0:
            logger.warning(
                f"All {ports_total} detected COM port(s) are busy/in-use. "
                "Another application (e.g. a serial terminal) may have the port open."
            )
        else:
            logger.warning(
                f"No compatible scale detected during auto-detect "
                f"({ports_probed} probed, {ports_busy} busy of {ports_total} total ports). "
                "Possible causes: wrong baud/parity, disconnected cable, "
                "or the scale requires a query command to respond."
            )
        return None

    async def _probe_all_ports(self, requested_port: Optional[str] = None) -> Dict[str, Any]:
        """Scan every detected port and probe it for scale-like traffic."""
        port_profiles: List[PortInfo] = []
        if requested_port:
            port_profiles.append(
                self._build_port_profile(
                    requested_port,
                    status="probing",
                    availability="unknown",
                    suggested_action="",
                )
            )
        else:
            port_profiles = await self.scan_ports()

        results: List[Dict[str, Any]] = []
        candidates: List[Dict[str, Any]] = []
        for port_profile in port_profiles:
            result = await self._probe_port(port_profile)
            results.append(result)
            if result.get("compatible"):
                candidates.append(result)

        return {"ports": results, "candidates": candidates}

    async def _probe_port(self, port_info: Any) -> Dict[str, Any]:
        """
        Try common serial settings to determine whether the port contains scale data.

        For each combination of baud/parity/stop-bits, this method:
          1. Opens the port (via asyncio.to_thread).
          2. Sends a short nudge/query to prompt request-response scales to reply.
          3. Reads any available data.
          4. Checks if the response looks like scale data.

        This fixes the issue where request-response scales never transmit without
        being first queried, causing auto-detect to always return 'no response'.
        """
        try:
            import serial
        except ImportError as exc:
            raise RuntimeError("PySerial is not installed. Install pyserial to scan serial devices.") from exc

        if isinstance(port_info, PortInfo):
            port_name = port_info.port
            profile = port_info
        else:
            port_name = str(port_info)
            profile = self._build_port_profile(port_name)

        for baud_rate in BAUD_RATES:
            for parity in SUPPORTED_PARITIES:
                for stop_bits in SUPPORTED_STOP_BITS:

                    def _probe_sync(pn: str, br: int, pr: str, sb: int, t: float, wt: float) -> dict:
                        """
                        Synchronous probe of a single (port, baud, parity, stopbits) combination.
                        This is the function that runs inside asyncio.to_thread so the event
                        loop is never blocked.

                        1. Open serial port.
                        2. Send a short nudge/query to wake up request-response scales.
                        3. Read response data.
                        """
                        try:
                            s = serial.Serial(
                                port=pn,
                                baudrate=br,
                                bytesize=config.get("serial.data_bits", 8),
                                stopbits=sb,
                                parity=pr,
                                timeout=0.35,
                                write_timeout=0.35,
                            )
                            s.reset_input_buffer()
                            s.reset_output_buffer()

                            # Send probe queries to prompt request-response scales
                            # to transmit. Many industrial scales only send weight
                            # data when they receive a query/print command.
                            for query in PROBE_QUERIES:
                                try:
                                    s.write(query)
                                except Exception:
                                    pass  # Some ports may not support writing

                            # Give the scale time to respond
                            time.sleep(0.1)

                            data = s.read(128)
                            s.close()
                            return {"data": data, "error": None}
                        except serial.SerialException as exc:
                            return {"data": None, "error": str(exc)}
                        except (OSError, ValueError) as exc:
                            return {"data": None, "error": str(exc)}

                    result = await asyncio.to_thread(
                        _probe_sync,
                        port_name,
                        baud_rate,
                        parity,
                        stop_bits,
                        0.35,
                        0.35,
                    )

                    if result["error"] is None:
                        data = result["data"]
                        if data and self._looks_like_scale_data(data):
                            return {
                                "port": port_name,
                                "baud_rate": baud_rate,
                                "parity": parity,
                                "stop_bits": stop_bits,
                                "compatible": True,
                                "reason": "scale data detected",
                                "driver": profile.driver or self._infer_driver(profile.description, profile.manufacturer, profile.hardware_id),
                                "manufacturer": profile.manufacturer,
                                "description": profile.description,
                                "hardware_id": profile.hardware_id,
                                "status": "compatible",
                                "availability": "available",
                            }
                    else:
                        error_text = result["error"]
                        if "permission denied" in error_text.lower() or "access denied" in error_text.lower():
                            return {
                                "port": port_name,
                                "baud_rate": baud_rate,
                                "parity": parity,
                                "stop_bits": stop_bits,
                                "compatible": False,
                                "reason": "busy",
                                "driver": profile.driver or self._infer_driver(profile.description, profile.manufacturer, profile.hardware_id),
                                "manufacturer": profile.manufacturer,
                                "description": profile.description,
                                "hardware_id": profile.hardware_id,
                                "status": "busy",
                                "availability": "busy",
                                "details": {"error": error_text},
                            }
                        self._log_connection_failure(
                            "Port probe failed",
                            port=port_name,
                            baud_rate=baud_rate,
                            parity=parity,
                            stop_bits=stop_bits,
                            driver=profile.driver or self._infer_driver(profile.description, profile.manufacturer, profile.hardware_id),
                            error=Exception(error_text),
                            suggested_fix="Try another baud rate or check whether the port is connected to a scale.",
                        )

        return {
            "port": port_name,
            "baud_rate": None,
            "parity": None,
            "stop_bits": None,
            "compatible": False,
            "reason": "no response",
            "driver": profile.driver or self._infer_driver(profile.description, profile.manufacturer, profile.hardware_id),
            "manufacturer": profile.manufacturer,
            "description": profile.description,
            "hardware_id": profile.hardware_id,
            "status": "no-response",
            "availability": "unknown",
        }

    def _looks_like_scale_data(self, data: bytes) -> bool:
        """Check if data looks like it came from a scale."""
        try:
            text = data.decode("ascii", errors="ignore").strip()
            if not text:
                return False
            return bool(re.search(r"\d+\.?\d*", text))
        except Exception:
            return False

    def _normalize_parity(self, parity: str) -> str:
        """Normalize parity values to pyserial-compatible values."""
        try:
            import serial
        except ImportError:
            return "N"

        if not parity:
            return serial.PARITY_NONE

        parity_str = str(parity)
        normalized = PARITY_MAP.get(parity_str)
        if normalized:
            return normalized
        if parity_str in ["N", "E", "O", "M", "S"]:
            return parity_str
        logger.warning(f"Unrecognized parity value '{parity}', defaulting to 'N' (no parity)")
        return serial.PARITY_NONE

    def _log_connection_failure(
        self,
        message: str,
        *,
        port: Optional[str],
        baud_rate: Optional[int],
        parity: Optional[str],
        stop_bits: Optional[float],
        driver: Optional[str],
        error: Exception,
        suggested_fix: str,
    ) -> None:
        """Record a detailed failure log entry for serial diagnostics."""
        error_text = str(error)
        stack_trace = "".join(traceback.format_exception(type(error), error, error.__traceback__))
        logger.error(
            "%s | port=%s | baud=%s | parity=%s | stop_bits=%s | driver=%s | error=%s | suggested_fix=%s",
            message,
            port or "",
            baud_rate or "",
            parity or "",
            stop_bits or "",
            driver or "",
            error_text,
            suggested_fix,
        )
        logger.debug(stack_trace)
        self._errors.append(f"{message}: {error_text}")
        self._last_error = error_text

    def _friendly_error_message(self, error_text: str, port: Optional[str] = None) -> Tuple[str, str]:
        """Convert raw exceptions into user-friendly messages and suggested actions."""
        normalized = str(error_text).lower()
        if "permission denied" in normalized or "access denied" in normalized or "already open" in normalized:
            return (
                f"{port or 'The selected COM port'} is already in use.",
                f"Close the software currently using {port or 'the port'} and try again.",
            )
        if "does not exist" in normalized or "not found" in normalized or "no such file" in normalized:
            return (
                f"No compatible weighing scale detected on {port or 'the selected port'}.",
                "Connect the USB cable and verify the scale is powered on.",
            )
        if "driver" in normalized or "usb" in normalized or "unknown device" in normalized:
            return (
                "Driver not installed or the USB device is not recognized.",
                "Install the correct USB-to-serial driver for the scale adapter.",
            )
        if "parity" in normalized or "baud" in normalized or "stop" in normalized or "data bits" in normalized:
            return (
                "Invalid serial configuration.",
                "Check parity, baud rate, stop bits, and data bits.",
            )
        return (
            "Scale connected but not responding.",
            "Verify that the scale baud rate and serial protocol match the equipment.",
        )

    # ==================== CONNECTION ====================

    async def connect(
        self, port: Optional[str] = None, baud_rate: Optional[int] = None
    ) -> ScaleCommandResponse:
        """
        Connect to a scale on the specified port.

        Priority order for determining which port to use:
          1. Explicit `port` argument passed by caller
          2. `serial.port` from config.json (persistent configuration)
          3. Auto-detect across all available ports

        Same priority for baud_rate:
          1. Explicit `baud_rate` argument passed by caller
          2. `serial.baud_rate` from config.json
          3. Auto-detect baud rate on the selected port
        """
        async with self._lock:
            if self._connected:
                return ScaleCommandResponse(
                    success=False, message="Already connected to a scale"
                )

            try:
                import serial

                # ---- RESOLVE PORT ----
                if not port:
                    port = config.get("serial.port", None)
                    if port:
                        logger.info(f"Using configured port from config.json: {port}")
                    else:
                        logger.info("No port specified and no configured port; starting auto-detect.")
                        detected = await self.auto_detect_port()
                        if not detected:
                            return ScaleCommandResponse(
                                success=False,
                                message="No COM ports found. Please check scale connection.",
                            )
                        port = detected

                # ---- RESOLVE BAUD RATE ----
                if not baud_rate:
                    baud_rate = config.get("serial.baud_rate", None)
                    if baud_rate:
                        logger.info(f"Using configured baud rate from config.json: {baud_rate}")
                    else:
                        logger.info("No baud rate specified; starting baud auto-detect.")
                        baud_rate = await self._auto_detect_baud(port)

                # Normalize parity value to pyserial-compatible format
                parity_value = self._normalize_parity(config.get("serial.parity", "N"))
                logger.debug(f"Using parity: {parity_value} (from config: {config.get('serial.parity', 'N')})")

                # ---- Open serial connection (offloaded to thread) ----
                def _open_serial_sync(pn: str, br: int, pr: str) -> serial.Serial:
                    """Synchronously open a serial port. Runs inside asyncio.to_thread."""
                    return serial.Serial(
                        port=pn,
                        baudrate=br,
                        bytesize=config.get("serial.data_bits", 8),
                        stopbits=config.get("serial.stop_bits", 1),
                        parity=pr,
                        timeout=config.get("serial.timeout", 2.0),
                    )

                self._serial = await asyncio.to_thread(
                    _open_serial_sync,
                    port,
                    baud_rate or 9600,
                    parity_value,
                )

                self._port = port
                self._baud_rate = baud_rate or 9600
                self._connected = True
                self._start_time = time.time()
                self._running = True
                self._reconnect_count = 0
                self._last_error = None

                logger.info(
                    f"Connected to scale on {port} at {self._baud_rate} baud"
                )

                # Start background tasks
                self._reader_task = asyncio.create_task(self._read_loop())
                self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())

                self._notify_status()

                return ScaleCommandResponse(
                    success=True,
                    message=f"Connected to {port} at {self._baud_rate} baud",
                    data={
                        "port": port,
                        "baud_rate": self._baud_rate,
                        "brand": self._brand,
                    },
                )

            except ImportError:
                return ScaleCommandResponse(
                    success=False,
                    message="PySerial is not installed. Run: pip install pyserial",
                )
            except serial.SerialException as e:
                error_msg = str(e)
                self._last_error = error_msg
                self._errors.append(error_msg)
                logger.error(f"Serial connection failed on {port}: {error_msg}")

                if "Permission denied" in error_msg:
                    return ScaleCommandResponse(
                        success=False,
                        message=f"Permission denied for {port}. Close other applications using this port.",
                    )
                elif "FileNotFoundError" in error_msg or "does not exist" in error_msg:
                    return ScaleCommandResponse(
                        success=False,
                        message=f"Port {port} does not exist. Check scale connection.",
                    )
                elif "Access is denied" in error_msg or "AccessError" in error_msg:
                    return ScaleCommandResponse(
                        success=False,
                        message=f"Access denied for {port}. Port may be in use by another application.",
                    )
                else:
                    return ScaleCommandResponse(
                        success=False,
                        message=f"Failed to connect: {error_msg}",
                    )
            except Exception as e:
                error_msg = str(e)
                self._last_error = error_msg
                self._errors.append(error_msg)
                logger.error(f"Unexpected connection error: {error_msg}")
                return ScaleCommandResponse(
                    success=False, message=f"Unexpected error: {error_msg}"
                )

    async def _auto_detect_baud(self, port: str) -> Optional[int]:
        """
        Auto-detect the correct baud rate for a scale.

        Each serial open/read/close operation is wrapped in asyncio.to_thread
        so the event loop remains responsive during the multi-configuration probe.
        Also sends a nudge/query before reading to support request-response scales.
        """
        import serial

        for config_item in SERIAL_CONFIGS:

            def _probe_baud_sync(pn: str, br: int, bs: int, sb: int, pr: str, t: float) -> Optional[int]:
                """
                Synchronously probe a single baud rate. Returns the baud rate
                if scale data was detected, or None.
                Runs inside asyncio.to_thread.
                """
                try:
                    s = serial.Serial(
                        port=pn,
                        baudrate=br,
                        bytesize=bs,
                        stopbits=sb,
                        parity=pr,
                        timeout=t,
                    )
                    s.reset_input_buffer()
                    s.reset_output_buffer()

                    # Send nudge queries to wake up request-response scales
                    for query in PROBE_QUERIES:
                        try:
                            s.write(query)
                        except Exception:
                            pass
                    time.sleep(0.1)

                    data = s.read(100)
                    s.close()

                    if data and self._looks_like_scale_data(data):
                        return br
                    return None
                except Exception:
                    return None

            detected_baud = await asyncio.to_thread(
                _probe_baud_sync,
                port,
                config_item["baudrate"],
                config_item["bytesize"],
                config_item["stopbits"],
                config_item["parity"],
                1.0,
            )
            if detected_baud:
                logger.info(
                    f"Auto-detected baud rate: {detected_baud} on {port}"
                )
                return detected_baud

        logger.warning(f"Could not auto-detect baud rate for {port}, using 9600")
        return 9600

    async def disconnect(self) -> ScaleCommandResponse:
        """Disconnect from the scale."""
        async with self._lock:
            self._running = False
            self._reading = False

            # Cancel background tasks
            for task in [self._reader_task, self._reconnect_task, self._heartbeat_task]:
                if task and not task.done():
                    task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass

            self._reader_task = None
            self._reconnect_task = None
            self._heartbeat_task = None

            # Close serial port
            if self._serial:
                try:
                    self._serial.close()
                except Exception as e:
                    logger.error(f"Error closing serial port: {e}")
                self._serial = None

            self._connected = False
            self._port = None
            self._baud_rate = None
            self._tare_offset = 0.0

            logger.info("Disconnected from scale")
            self._notify_status()

            return ScaleCommandResponse(success=True, message="Disconnected")

    # ==================== READ LOOP ====================

    async def _read_loop(self):
        """Continuous read loop for weight data."""
        buffer = b""
        consecutive_errors = 0
        max_consecutive_errors = 10

        while self._running and self._connected:
            try:
                if not self._serial or not self._serial.is_open:
                    await self._handle_disconnection()
                    break

                # Read available data
                if self._serial.in_waiting:
                    data = self._serial.read(self._serial.in_waiting)
                    buffer += data
                    consecutive_errors = 0

                    # Process complete lines
                    lines = buffer.split(b"\r\n")
                    if len(lines) > 1:
                        buffer = lines[-1]  # Keep incomplete line
                        for line in lines[:-1]:
                            if line.strip():
                                await self._process_line(line)
                else:
                    # No data available, small sleep to prevent busy-wait
                    await asyncio.sleep(config.get("scale.read_interval", 0.05))

            except asyncio.CancelledError:
                break
            except Exception as e:
                consecutive_errors += 1
                error_msg = f"Read loop error ({consecutive_errors}/{max_consecutive_errors}): {e}"
                logger.warning(error_msg)

                if consecutive_errors >= max_consecutive_errors:
                    logger.error("Too many consecutive errors, triggering reconnect")
                    await self._handle_disconnection()
                    break

                await asyncio.sleep(0.1)

    async def _process_line(self, line: bytes):
        """Process a single line of serial data."""
        try:
            text = line.decode("ascii", errors="ignore").strip()
            if not text:
                return

            self._packets_received += 1

            # Try to extract weight using various patterns
            weight = self._parse_weight(text)

            if weight is not None:
                # Apply tare offset
                displayed_weight = weight - self._tare_offset
                if displayed_weight < 0:
                    displayed_weight = 0.0

                # Check for overload/underload
                overload = weight > config.get("scale.weight_max", 1000.0)
                underload = weight < config.get("scale.weight_min", 0.1) and weight > 0

                # Determine stability (simple heuristic: small change from last reading)
                stable = abs(weight - self._last_weight) < config.get(
                    "scale.stable_threshold", 0.05
                )

                self._last_weight = weight
                self._last_stable = stable

                reading = WeightReading(
                    weight=round(displayed_weight, 2),
                    stable=stable,
                    units=config.get("scale.units", "grams"),
                    timestamp=datetime.now().isoformat(),
                    port=self._port,
                    device_name=f"Scale on {self._port}",
                    overload=overload,
                    underload=underload,
                )

                # Notify callbacks
                for cb in self._weight_callbacks:
                    try:
                        if asyncio.iscoroutinefunction(cb):
                            await cb(reading)
                        else:
                            cb(reading)
                    except Exception as e:
                        logger.error(f"Weight callback error: {e}")

        except Exception as e:
            logger.debug(f"Line processing error: {e}")

    def _parse_weight(self, text: str) -> Optional[float]:
        """Parse weight value from scale output text."""
        # Try each pattern
        for pattern in WEIGHT_PATTERNS:
            match = pattern.search(text)
            if match:
                try:
                    weight = float(match.group(1))
                    # Sanity check
                    if 0 < weight < 10000:
                        return weight
                except (ValueError, IndexError):
                    continue

        # Fallback: try to find any number in the text
        numbers = re.findall(r"(\d+\.?\d*)", text)
        for num in numbers:
            try:
                weight = float(num)
                if 0 < weight < 10000:
                    return weight
            except ValueError:
                continue

        return None

    # ==================== HEARTBEAT ====================

    async def _heartbeat_loop(self):
        """Periodic heartbeat to check connection health."""
        while self._running and self._connected:
            try:
                await asyncio.sleep(config.get("websocket.heartbeat_interval", 5.0))

                if self._serial and not self._serial.is_open:
                    logger.warning("Heartbeat detected closed port")
                    await self._handle_disconnection()
                    break

                # Check if we've been reading data
                if self._packets_received == 0 and self._connected:
                    logger.warning("No data received from scale, possible issue")

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Heartbeat error: {e}")

    # ==================== RECONNECTION ====================

    async def _handle_disconnection(self):
        """Handle unexpected disconnection with auto-reconnect."""
        self._connected = False
        self._packets_lost += 1
        error_msg = f"Connection lost on {self._port}"
        self._last_error = error_msg
        self._errors.append(error_msg)
        logger.warning(error_msg)
        self._notify_status()

        # Clean up serial
        if self._serial:
            try:
                self._serial.close()
            except Exception:
                pass
            self._serial = None

        # Auto-reconnect if enabled
        if config.get("serial.auto_reconnect", True):
            self._reconnect_task = asyncio.create_task(self._reconnect_loop())

    async def _reconnect_loop(self):
        """
        Attempt to reconnect with exponential backoff.

        Each serial open attempt is wrapped in asyncio.to_thread to avoid
        blocking the event loop during reconnection attempts.
        """
        import serial

        max_retries = config.get("serial.max_retries", 10)
        base_interval = config.get("serial.reconnect_interval", 3.0)
        use_backoff = config.get("serial.exponential_backoff", True)

        for attempt in range(1, max_retries + 1):
            if not self._running:
                break

            delay = base_interval * (2 ** (attempt - 1) if use_backoff else 1)
            delay = min(delay, 60.0)  # Cap at 60 seconds

            logger.info(
                f"Reconnect attempt {attempt}/{max_retries} in {delay:.1f}s..."
            )

            await asyncio.sleep(delay)

            def _test_port_sync(pn: str, br: int, t: float) -> bool:
                """Synchronously test if port can be opened. Runs in asyncio.to_thread."""
                try:
                    s = serial.Serial(port=pn, baudrate=br, timeout=t)
                    s.close()
                    return True
                except serial.SerialException:
                    return False
                except Exception:
                    return False

            port_available = await asyncio.to_thread(
                _test_port_sync,
                self._port,
                self._baud_rate or 9600,
                1.0,
            )

            if port_available:
                # Reconnect
                result = await self.connect(port=self._port, baud_rate=self._baud_rate)
                if result.success:
                    self._reconnect_count += 1
                    logger.info(f"Reconnected successfully after {attempt} attempts")
                    return

        logger.error(f"Failed to reconnect after {max_retries} attempts")
        self._last_error = f"Reconnect failed after {max_retries} attempts"
        self._notify_status()

    # ==================== COMMANDS ====================

    async def tare(self) -> TareResponse:
        """Tare the scale (zero out current weight)."""
        async with self._lock:
            if not self._connected:
                return TareResponse(
                    success=False, message="Scale not connected"
                )

            self._tare_offset = self._last_weight
            logger.info(f"Tare set: offset = {self._tare_offset:.2f}g")

            # Send tare command if scale supports it
            try:
                if self._serial and self._serial.is_open:
                    # Common tare commands for different brands
                    tare_commands = {
                        "and": b"T\r\n",
                        "ohaus": b"T\r\n",
                        "mettler": b"T\r\n",
                        "shimadzu": b"T\r\n",
                        "cas": b"T\r\n",
                        "generic": b"T\r\n",
                    }
                    cmd = tare_commands.get(self._brand, b"T\r\n")
                    self._serial.write(cmd)
            except Exception as e:
                logger.warning(f"Could not send tare command: {e}")

            return TareResponse(
                success=True,
                message=f"Tare set. Offset: {self._tare_offset:.2f}g",
                previous_weight=self._tare_offset,
            )

    async def zero(self) -> TareResponse:
        """Zero the scale."""
        return await self.tare()

    async def restart(self) -> ScaleCommandResponse:
        """Restart the scale connection."""
        await self.disconnect()
        await asyncio.sleep(1)
        return await self.connect(port=self._port, baud_rate=self._baud_rate)

    # ==================== READING CONTROL ====================

    def start_reading(self):
        """Start active reading mode."""
        self._reading = True
        logger.info("Reading started")
        self._notify_status()

    def stop_reading(self):
        """Stop active reading mode."""
        self._reading = False
        logger.info("Reading stopped")
        self._notify_status()

    # ==================== STATUS ====================

    def get_status(self) -> ScaleStatus:
        """Get current scale status."""
        return ScaleStatus(
            connected=self._connected,
            port=self._port,
            baud_rate=self._baud_rate,
            brand=self._brand,
            reading=self._reading,
            stable=self._last_stable,
            units=config.get("scale.units", "grams"),
            uptime=time.time() - self._start_time if self._start_time else 0.0,
            packets_received=self._packets_received,
            packets_lost=self._packets_lost,
            reconnect_count=self._reconnect_count,
            last_error=self._last_error,
        )

    def get_last_reading(self) -> WeightReading:
        """Get the last weight reading."""
        return WeightReading(
            weight=round(self._last_weight - self._tare_offset, 2),
            stable=self._last_stable,
            units=config.get("scale.units", "grams"),
            timestamp=datetime.now().isoformat(),
            port=self._port,
            device_name=f"Scale on {self._port}" if self._port else None,
        )

    # ==================== CALLBACKS ====================

    def on_weight(self, callback: Callable):
        """Register a weight reading callback."""
        self._weight_callbacks.append(callback)
        return lambda: self._weight_callbacks.remove(callback)

    def on_status_change(self, callback: Callable):
        """Register a status change callback."""
        self._status_callbacks.append(callback)
        return lambda: self._status_callbacks.remove(callback)

    def _notify_status(self):
        """Notify status change callbacks."""
        status = self.get_status()
        for cb in self._status_callbacks:
            try:
                if asyncio.iscoroutinefunction(cb):
                    asyncio.ensure_future(cb(status))
                else:
                    cb(status)
            except Exception as e:
                logger.error(f"Status callback error: {e}")

    # ==================== CLEANUP ====================

    async def cleanup(self):
        """Clean up all resources."""
        logger.info("Cleaning up serial service")
        self._running = False
        for task in [self._reader_task, self._reconnect_task, self._heartbeat_task]:
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass

        if self._serial:
            try:
                self._serial.close()
            except Exception:
                pass
            self._serial = None

        self._connected = False
        self._weight_callbacks.clear()
        self._status_callbacks.clear()
        logger.info("Serial service cleaned up")