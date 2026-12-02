#! @KPYTHON3@
""" Thorlabs FW102C controller class """

from errno import EISCONN
import socket
import threading
import time
from typing import Union

from hardware_device_base import HardwareMotionBase

class FilterWheelController(HardwareMotionBase):
    """ Handle all correspondence with the serial interface of the
        Thorlabs FW102C filter wheel.
    """
    host = ''
    port = 0
    initialized = False

    revision = None

    # sensors=0 sleeps the position sensor LED while the wheel is idle,
    # sensors=1 keeps it always on
    SENSORS_IDLE_OFF = 0
    SENSORS_ALWAYS_ON = 1
    SENSOR_MODES = {str(SENSORS_IDLE_OFF): False, str(SENSORS_ALWAYS_ON): True}

    def __init__(self, log: bool = True, logfile: str = __name__.rsplit(".", 1)[-1]):

        self.lock = threading.Lock()
        self.socket = None

        self.limits = {}

        #initialize Logging through Harware Base Class
        super().__init__(log=log,logfile=logfile)

    def disconnect(self):
        """ Disconnect controller. """

        try:
            self.socket.shutdown(socket.SHUT_RDWR)
            self.socket.close()
            self.socket = None
            if self.logger:
                self.report_info("Disconnected controller")
            self._set_connected (False)

        except OSError as e:
            if self.logger:
                self.report_error(f"Disconnection error: {e.strerror}")
            self._set_connected(False)
            self.socket = None


    def connect(self, host, port): # pylint: disable=W0221
        """ Connect to controller. """
        if self.validate_connection_params((host, port)):
            self.host = host
            self.port = port
            if self.socket is None:
                self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                self.socket.connect((host, port))
                self.report_info(f"Connected to {host}:{port}")
                self._set_connected(True)

            except OSError as e:
                if e.errno == EISCONN:
                    self.report_info("Already connected")
                    self._set_connected(True)
                else:
                    self.report_error(f"Connection error: {e.strerror}")
                    self._set_connected(False)
            # clear socket
            if self.is_connected():
                self._clear_socket()

    def _clear_socket(self):
        """ Clear socket buffer. """
        if self.socket is not None:
            self.socket.setblocking(False)
            while True:
                try:
                    _ = self.socket.recv(1024)
                except BlockingIOError:
                    break
            self.socket.setblocking(True)

    def initialize(self) -> bool:
        """ Initialize the filter wheel. """

        save = False

        # Give it an initial dummy command to flush out the buffer.
        self._send_command('*idn?')

        self.revision = self._send_command('*idn?')

        # Leave the saved sensor mode alone; stray light is an observing choice

        self.report_info(f"Position sensor LED always on: {self.get_light()}")

        # Make sure the wheel is set to move at "high" speed,
        # which takes ~3 seconds to rotate 180 degrees.

        speed = self._send_command('speed?')

        if speed != '1':
            self._send_command('speed=1')
            save = True

        # Make sure the external trigger is in 'output' mode.

        trigger = self._send_command('trig?')

        if trigger != '1':
            self._send_command('trig=1')
            save = True

        if save:
            self._send_command('save')

        limits = self.get_limits()
        for key, value in limits.items():
            self.limits[key] = value

        self.initialized = True
        return self.initialized


    def _send_command(self, command: str) -> Union[str, None]: # pylint: disable=W0221
        """ Wrapper to issue_command(), ensuring the command lock is
            released if an exception occurs.

        :param command: String, command to issue.

        """

        with self.lock:
            try:
                result = self._issue_command(command)
                if '?' in command and result is None:
                    self.report_error(f"Failed to get response from command: {command}")
            except Exception as e:
                self.report_error(f"Error sending command: {command}")
                raise IOError(f"Failed to issue command: {command}") from e
            self.report_info("Command sent to filter wheel")

        return result

    def _issue_command(self, command) -> Union[str, None]:
        """ Wrapper to send/receive with error checking and retries.

        :param command: String, command to issue.

        """
        # pylint: disable=too-many-branches, too-many-statements
        if not self.is_connected():
            self.report_info('connecting')
            self.connect(self.host, self.port)

        retries = 3
        reply = b''
        send_command = f"{command}\r".encode('utf-8')
        delimiter = b'>'

        if 'pos=' in command:
            # The next response will wait
            # until the filter wheel is
            # actually in position.
            timeout = 5
        elif command == 'save':
            # Saving blocks until the EEPROM write completes
            timeout = 5
        else:
            timeout = 1

        while retries > 0:
            self.report_info(f"sending command {send_command}")
            try:
                self.socket.send(send_command)

            except socket.error:
                self.report_error(
                    f"Failed to send command, re-opening socket, {retries} retries "
                    f"remaining")
                self.disconnect()
                self.connect(self.host, self.port)
                if not self.is_connected():
                    self.report_error('Could not reconnect to controller, aborting')
                    return None
                retries -= 1
                continue

            # Wait for a complete reply (ending in the '>' prompt). Each recv is
            # bounded by the time left, so a silent controller cannot block forever.
            reply = self._wait_for_reply(delimiter, timeout)

            if delimiter not in reply:
                # No reply, or only part of one. Don't log here, because it
                # happens a lot when the controller is unresponsive. Drop any
                # partial reply so it cannot pollute the next one, and try again.
                retries -= 1
                self._clear_socket()
                continue
            break

        if retries <= 0:
            self.report_error("Failed to send command.")
            raise RuntimeError('unable to successfully issue command: ' + repr(command))

        reply = reply.decode('utf-8')

        # For a command with a reply, the response always looks like:
        #
        #    command\rreply\r>
        #
        # For commands that do not have a reply, the response is:
        #
        #    command\r>

        if command[-1] == '?':
            expected = 3
        else:
            expected = 2

        chunks = reply.split('\r')

        if len(chunks) != expected:
            raise ValueError(f"unexpected number of fields in response: {repr(reply)}")

        if expected == 3:
            return chunks[1]

        return None

    def _wait_for_reply(self, delimiter: bytes, timeout: float) -> bytes:
        """ Read from the socket until the delimiter arrives or time runs out.

        :param delimiter: Bytes that end a complete reply.
        :param timeout: Float, seconds to wait for the whole reply.
        :return: Whatever was received; may be empty or incomplete.

        """
        reply = b''
        start = time.time()
        time.sleep(0.1)
        try:
            while delimiter not in reply:
                remaining = timeout - (time.time() - start)
                if remaining <= 0:
                    break
                self.socket.settimeout(remaining)
                try:
                    chunk = self.socket.recv(1024)
                except OSError:
                    # Timed out (socket.timeout / ETIMEDOUT) or the read failed
                    break
                if not chunk:
                    # The controller closed the connection
                    break
                reply += chunk
                self.report_info(f"reply: {reply}")
        finally:
            # Back to plain blocking mode for everything else
            self.socket.settimeout(None)
        return reply

    def _set_pcount(self, pcount:int) -> bool:
        """ Set the pcount of the filter wheel.
        :param pcount: Int, pcount to set.
        """
        self._send_command(f'pcount={pcount}')
        time.sleep(0.1)
        reply = self._send_command("pcount?")
        if reply != str(pcount):
            self.report_error(f"pcount not set: {pcount}")
            return False
        self.report_info(f"pcount set: {pcount}")
        return True

    def get_pos(self) -> Union[int, None]:  # pylint: disable=W0221
        """ Get the current position from the controller."""
        pos = self._send_command('pos?')
        if pos is not None:
            return int(pos)
        self.report_error("Failed to get position.")
        return None

    def set_pos(self, target: int) -> bool:  # pylint: disable=W0221
        """ Move the filter wheel to the target position.

        :param target: Int, target position to move.

        """
        if not self.initialized:
            self.initialize()

        try:
            target = int(target)
        except ValueError:
            self.report_error(f"invalid target position: {target}")
            return False

        if self.limits["1"][0] <= target <= self.limits["1"][1]:
            command = f"pos={target:d}"

            response = self._send_command(command)

            if response is not None:
                raise RuntimeError(f"error response to command: {response}")

            current = int(self.get_pos())

            if current != target:
                self.report_error(
                    f"wound up at position {current:d} instead of commanded {target:d}")
                return False
            return True

        self.report_error(f"target position out of range: {target:d}")
        return False

    def get_light(self) -> Union[bool, None]:
        """ Get the position sensor LED mode.

        :return: True if the LED is always on, False if it turns off while the
                 wheel is idle, None if the mode could not be read.

        """
        reply = self._send_command('sensors?')

        if reply in self.SENSOR_MODES:
            return self.SENSOR_MODES[reply]

        self.report_error(f"Failed to get position sensor LED mode: {reply}")
        return None

    def set_light(self, on: bool) -> bool:
        """ Set the position sensor LED mode and save it to the controller.

        The mode is written to EEPROM, so it survives a power cycle. The
        controller has no always-off mode, because the wheel needs the sensor
        to index a filter, so the LED is lit while the wheel moves either way.

        :param on: Bool, True keeps the LED always on, False lets it turn off
                   while the wheel is idle to reduce stray light.

        """
        mode = self.SENSORS_ALWAYS_ON if on else self.SENSORS_IDLE_OFF

        response = self._send_command(f'sensors={mode:d}')

        if response is not None:
            raise RuntimeError(f"error response to command: {response}")

        self._send_command('save')

        current = self.get_light()

        if current != on:
            self.report_error(
                f"position sensor LED is {current} instead of commanded {on}")
            return False
        return True

    #Required abstract baseclass methods
    def _read_reply(self):
        """Receive a reply from the device.
        :return: The reply or None if no reply was received."""
        #Not needed for this device
        return NotImplemented

    # abstract Motion methods below
    def close_loop(self):
        """Close the loop for the hardware motion device."""
        return True

    def is_loop_closed(self):
        """Check if the hardware motion device is closed loop."""
        return True

    def home(self):
        """Home the hardware motion device."""
        return True

    def is_homed(self):
        """Check if the hardware motion device is homed."""
        return True

    def get_limits(self) -> Union[dict, None]:
        """Get the limits of the hardware motion device."""
        reply = self._send_command('pcount?')
        if reply is not None:
            return {"1": (1, int(reply))}
        self.report_error("Failed to get limits.")
        return None

# end of class Controller
