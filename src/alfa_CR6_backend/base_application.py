# coding: utf-8

# pylint: disable=missing-docstring
# pylint: disable=logging-format-interpolation
# pylint: disable=line-too-long
# pylint: disable=invalid-name
# pylint: disable=too-many-lines
# pylint: disable=logging-fstring-interpolation, consider-using-f-string

import os
import time
import traceback
import asyncio
import json
import logging
import redis
import re
import threading

import logging.handlers

from concurrent.futures import ThreadPoolExecutor
from functools import partial
from collections import OrderedDict
from decimal import Decimal

from PyQt5.QtCore import QEventLoop      # pylint: disable=no-name-in-module
from PyQt5.QtWidgets import QApplication  # pylint: disable=no-name-in-module

from sqlalchemy.orm.exc import NoResultFound  # pylint: disable=import-error

import aiohttp  # pylint: disable=import-error

from alfa_CR6_backend.models import (
    DATABASE_CLEANUP_MODELS, Order, Jar, Event, Document,
    decompile_barcode)
from alfa_CR6_backend.database_cleanup import (
    cleanup_pending_database, detect_pending_tables,
    seconds_until_next_local_midnight)
from alfa_CR6_backend.globals import (
    UI_PATH,
    KEYBOARD_PATH,
    EPSILON,
    get_version,
    tr_,
    import_settings)

from alfa_CR6_backend.machine_head import MachineHead
from alfa_CR6_backend.order_parser import OrderParser
from alfa_CR6_backend.package_label import (
    build_shuttle_barcode_size_map,
    normalize_shuttle_barcode_label_text,
)
from alfa_CR6_backend.sound_player import play_refill_alarm, stop_refill_alarm
from alfa_CR6_backend.ws_server import WsServer
from alfa_CR6_frontend.chromium_wrapper import ChromiumWrapper
from alfa_CR6_frontend.dialogs import ModalMessageBox


# Temporarily disabled: do not show the modal while active jar runners reach
# their next wait point after the carousel has been frozen.
SHOW_PENDING_OPERATIONS_MODAL = False
SHUTTLE_BARCODE_WAIT_TIMEOUT = 2.0


def get_dict_diff(dict1, dict2):
    set1 = set(dict1.items())
    set2 = set(dict2.items())
    diff = set1 ^ set2
    return dict(diff)

async def download_KCC_specific_gravity_lot(force_download=False, force_file_xfert=False): # pylint: disable=too-many-locals

    url_ = "https://kccrefinish.co.kr/file/filedownload/1QZUuT7Q003"
    tmp_file_path_ = "/opt/alfa_cr6/tmp/kcc_lot_specific_info.json"
    ret = False

    _hr = int(time.strftime("%H"))

    _skip_condition = not force_download and os.path.exists(tmp_file_path_)
    _skip_condition = _skip_condition and (_hr > 6 or (
                time.time() - int(os.path.getmtime(tmp_file_path_)) < 12 * 60 * 60))

    logging.warning(f'_hr:{_hr}, _skip_condition:{_skip_condition}')

    if not _skip_condition:

        async with aiohttp.ClientSession() as aiohttp_session:
            try:
                async with aiohttp_session.get(url_) as resp:
                    assert resp.ok, f"failure downloading url_:{url_}"

                    content = await resp.text()
                    with open(tmp_file_path_, 'w', encoding='UTF-8') as f:
                        f.write(content)
                        f.flush()

                    if QApplication.instance():
                        for ip, _, port in [i for i in QApplication.instance().settings.MACHINE_HEAD_IPADD_PORTS_LIST if i]:

                            logging.warning(f"ip:port {ip}:{port}")

                            if not force_file_xfert and ip in ["localhost", "127.0.0.1"]:
                                if os.getenv("IN_DOCKER", False) in ['1', 'true']:
                                    import shutil
                                    shutil.copy2(tmp_file_path_, "/opt/alfa_cr6/tmp/KCC_lot_specific_info.json")
                                    ret = True
                                    break
                                os.system(f"rsync {tmp_file_path_} /opt/alfa/data/KCC_lot_specific_info.json")
                                ret = True
                                break

                            with open(tmp_file_path_, 'rb') as f:
                                try:
                                    data = aiohttp.FormData()
                                    data.add_field('file', f, filename='kcc_lot_specific_info.json',
                                                   content_type='application/json; charset=utf-8')
                                    async with aiohttp_session.post(f'http://{ip}:{port}/admin/upload', data=data) as resp:
                                        resp_json = await resp.json()
                                        assert resp.ok and resp_json.get('result') == 'ok', f"failure uploading to:{ip}:{port}"
                                    ret = True
                                except Exception as e:  # pylint: disable=broad-except
                                    logging.error(traceback.format_exc())
                                    QApplication.instance().insert_db_event(
                                        name=str(e),
                                        level="ERROR",
                                        severity="",
                                        source="download_KCC_specific_gravity_lot",
                                        description="{} | {}".format(
                                            f"http://{ip}:{port}/admin/upload",
                                            traceback.format_exc()))

                                    QApplication.instance().main_window.open_alert_dialog(
                                        (url_, str(e)), fmt="error downloading file from:{}\n {}.\n", title="ERROR")

            except Exception as e:  # pylint: disable=broad-except
                logging.error(traceback.format_exc())
                if QApplication.instance():

                    QApplication.instance().insert_db_event(
                        name="DOWNLOAD", description=str(e), level="ERROR",
                        severity="", source="download_KCC_specific_gravity_lot")

                    QApplication.instance().main_window.open_alert_dialog(
                        (url_, str(e)), fmt="error downloading file from:{}\n {}.\n", title="ERROR")

    return ret


class SingletonMeta(type):
    _instances = {}

    def __call__(cls, *args, **kwargs):
        if cls not in cls._instances:
            instance = super().__call__(*args, **kwargs)
            cls._instances[cls] = instance
        return cls._instances[cls]


class RestoreMachineHelper(metaclass=SingletonMeta):

    def __init__(self, parent=None):
        self.json_file_path = self._json_file_path()
        self._ensure_file_exists()
        self.parent = parent

    @staticmethod
    def _json_file_path():
        _settings = import_settings()
        _path = os.path.join(_settings.DATA_PATH, "running_jars.json")

        return _path

    def _ensure_file_exists(self):
        if not os.path.exists(self.json_file_path):
            with open(self.json_file_path, 'w') as file:
                json.dump({}, file)

    def write_data(self, data):
        with open(self.json_file_path, 'w') as file:
            json.dump(data, file)

    def _read_unfiltered_data(self):
        try:
            with open(self.json_file_path, 'r') as file:
                return json.load(file)
        except FileNotFoundError:
            return {}

    def read_data(self):
        data = self._read_unfiltered_data()
        if not data:
            return OrderedDict()

        if logging.getLogger().isEnabledFor(logging.DEBUG):
            logging.debug('>>> data: %s', dict(data))

        ordine_pos = [
            "OUT", "LIFTL_UP", "LIFTL_DOWN", "F",
            "E", "D", "G", "LIFTR_DOWN", "LIFTR_UP",
            "C", "B", "A", "IN_A", "IN"
        ]

        def get_position_index(item):
            return ordine_pos.index(item[1]["pos"])

        valid_items = [
            (key, value) for key, value in data.items()
            if value.get("pos") in ordine_pos
        ]
        return OrderedDict(sorted(valid_items, key=get_position_index))

    def update_jar_data_position(self, jcode, updated_pos):
        # Le mutazioni devono partire dal contenuto grezzo: ``read_data`` e'
        # soltanto la vista ordinata delle posizioni recuperabili.
        jdata = dict(self._read_unfiltered_data())

        if jcode in jdata:
            jdata[jcode]["pos"] = updated_pos

        self.write_data(jdata)

    def store_jar_data(self, jar, pos, dispensation=None):

        logging.warning(f'storing data jar {jar} with pos {pos}')
        if jar:
            new_data = {
                f"{jar.barcode}": {
                    "pos": pos,
                    "jar_status": jar.status,
                    "dispensation": dispensation
                }
            }
            existing_data = dict(self._read_unfiltered_data())
            existing_data.update(new_data)
            self.write_data(existing_data)

    def start_restore_mode(self):
        logging.warning('Check conditions to start restore mode ..')
        return self.read_data()

    async def async_read_data(self):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.read_data)

    async def async_write_data(self, new_data):
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self.write_data, new_data)

    async def async_remove_jar_data(self, jcode):
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self.remove_jar_data, jcode)

    def remove_jar_data(self, jcode):
        # La vista pubblica ``read_data`` esclude intenzionalmente le
        # posizioni non recuperabili (per esempio "_"). La rimozione deve
        # invece operare sul JSON grezzo, altrimenti proprio quei record non
        # possono piu' essere cancellati.
        data = dict(self._read_unfiltered_data())

        if jcode not in data:
            logging.error(f'Jar code {jcode} not found in data.')
            return

        logging.warning(f'Removing Recovery data for jar {jcode}')
        del data[jcode]

        self.write_data(data)

    def recovery_task_deletion(self, jcode):
        if not self.parent:
            return
        self.parent.delete_jar_runner(jcode)
        self.remove_jar_data(jcode)

    def clear_list(self):
        self.write_data({})


class RedisOrderPublisher:
    def __init__(self, redis_url='redis://localhost',ch_name='cr_orders'):
        self.redis_url = redis_url
        self.ch_name=ch_name
        self.redis = None
        asyncio.ensure_future(self._setup_comm())

    async def _setup_comm(self):
        self.redis = redis.from_url(  # pylint: disable=no-member
            "redis://localhost")
        cmd_channel = self.redis.pubsub(ignore_subscribe_messages=True)
        cmd_channel.subscribe(self.ch_name)
        logging.info("Subscribed to channel: %s", self.ch_name)

    def publish_messages(self, data_message):
        if not self.redis:
            raise RuntimeError("Redis client is not initialized. Ensure the RedisOrderPublisher is properly set up.")
        message = json.dumps(data_message)
        self.redis.publish(self.ch_name, message)
        logging.warning(f"Channel {self.ch_name} - Published message: {message}")


class BarCodeReader: # pylint: disable=too-many-instance-attributes, too-few-public-methods

    BARCODE_DEVICE_KEY_CODE_MAP = {
        "KEY_SPACE": " ",
        "KEY_COMMA": ",",
        "KEY_DOT": ".",
        "KEY_KPCOMMA": ",",
        "KEY_KPDOT": ".",
        # digits
        "KEY_1": "1",
        "KEY_2": "2",
        "KEY_3": "3",
        "KEY_4": "4",
        "KEY_5": "5",
        "KEY_6": "6",
        "KEY_7": "7",
        "KEY_8": "8",
        "KEY_9": "9",
        "KEY_0": "0",
        # letters (needed for shuttle size barcodes)
        "KEY_A": "A", "KEY_B": "B", "KEY_C": "C", "KEY_D": "D", "KEY_E": "E",
        "KEY_F": "F", "KEY_G": "G", "KEY_H": "H", "KEY_I": "I", "KEY_J": "J",
        "KEY_K": "K", "KEY_L": "L", "KEY_M": "M", "KEY_N": "N", "KEY_O": "O",
        "KEY_P": "P", "KEY_Q": "Q", "KEY_R": "R", "KEY_S": "S", "KEY_T": "T",
        "KEY_U": "U", "KEY_V": "V", "KEY_W": "W", "KEY_X": "X", "KEY_Y": "Y",
        "KEY_Z": "Z",
    }

    BARCODE_LEN = 12

    def __init__(
            self,
            barcode_handler,
            identification_string,
            exception_handler=None,
            manual_input=False,
            accept_any_len=False,
            skip_alfa_validation=False
    ):

        self.barcode_handler = barcode_handler
        self._identification_string = identification_string
        self.exception_handler = exception_handler
        self.manual_input=manual_input

        self.last_read_event_time = 0
        self.last_read_event_buffer = '-'

        self._device = None
        self._accept_any_len = accept_any_len
        self._skip_alfa_validation = skip_alfa_validation

    def __open_device(self, evdev):

        device_list = [evdev.InputDevice(p) for p in evdev.list_devices()]
        device_list.sort(key=str)
        for device_ in device_list:
            logging.warning(f"device_:{ device_ }")
            s_ = str(device_)

            if self._identification_string in s_:
                self._device = device_
                logging.warning(f"BARCODE DEVICE FOUND. self._device:{ self._device }")
                break

    async def __on_buffer_read(self, buffer):
        ret = None
        if not isinstance(buffer, str):
            logging.warning("format mismatch! barcode is not text: %r", buffer)
        elif not self._accept_any_len and len(buffer) != self.BARCODE_LEN:
            logging.warning(f"format mismatch! buffer:{buffer}")
        else:
            t = time.time()
            logging.debug("buffer:%s", buffer)
            if self.last_read_event_buffer == buffer and t - self.last_read_event_time < 5.0:
                # filter out reading events with the same value, in the time interval of 5 sec
                pass
            else:
                if not self._skip_alfa_validation:
                    if not self.is_valid_alfa_barcode(buffer):
                        logging.error(f"not valid ALFA barcode! buffer:{buffer}")
                        return
                if self.barcode_handler:
                    try:
                        ret = await self.barcode_handler(buffer)
                        if ret:
                            self.last_read_event_buffer = buffer[:]
                            self.last_read_event_time = t
                    except Exception as e:  # pylint: disable=broad-except
                        if self.exception_handler:
                            self.exception_handler(e)
                        else:
                            logging.error(traceback.format_exc())
        return ret

    async def run(self):

        try:

            _settings = import_settings()

            import evdev  # pylint: disable=import-error, import-outside-toplevel

            self.__open_device(evdev)

            if not self._device:
                logging.error("****** !!!! BARCODE DEVICE NOT FOUND !!! ******")
            else:

                self._device.grab()  # become the sole recipient of all incoming input events from this device
                self.last_read_event_time = 0
                self.last_read_event_buffer = '-'
                buffer = ""
                async for event in self._device.async_read_loop():
                    keyEvent = evdev.categorize(event)
                    type_key_event = evdev.ecodes.EV_KEY  # pylint:  disable=no-member
                    # ~ logging.warning(f"type_key_event:{type_key_event} ({event.type})")
                    if event.type == type_key_event and keyEvent.keystate == 0:  # key_up = 0

                        if getattr(_settings, 'MANUAL_BARCODE_INPUT', False):
                            continue
                        if keyEvent.keycode == "KEY_ENTER":
                            # le etichette jar/pigmento sono stampate in EAN-13:
                            # la pistola trasmette anche il check digit (13a cifra),
                            # che va scartato prima della validazione a 12.
                            value = buffer if self._accept_any_len else buffer[:self.BARCODE_LEN]
                            await self.__on_buffer_read(value)
                            buffer = ""
                        else:
                            filtered_ch_ = self.BARCODE_DEVICE_KEY_CODE_MAP.get(keyEvent.keycode)
                            if filtered_ch_:
                                buffer += filtered_ch_

        except asyncio.CancelledError:
            pass
        except ImportError:
            logging.warning("cannot import evdev, runinng without barcode reader.")
        except Exception as e:  # pylint: disable=broad-except
            if self.exception_handler:
                self.exception_handler(e)
            else:
                logging.error(traceback.format_exc())

    async def manual_read(self, buffer: str):

        try:
            assert self.manual_input
            logging.warning("Calling __on_buffer_read()")
            await self.__on_buffer_read(buffer)
        except Exception as e:  # pylint: disable=broad-except
            if self.exception_handler:
                self.exception_handler(e)
            else:
                logging.error(traceback.format_exc())

    @staticmethod
    def is_valid_alfa_barcode(buffer):
        if not isinstance(buffer, str):
            return False
        if not re.fullmatch(r"[0-9]{12}", buffer):
            return False

        year = int(buffer[:2])
        if not 20 <= year <= 40:
            return False

        # Il formato generato da compile_barcode e' YYMMDD + progressivo
        # ordine (3 cifre) + indice jar (3 cifre). Il DB resta autorevole per
        # progressivo e indice, mentre qui scartiamo rumore e date impossibili.
        try:
            time.strptime(buffer[:6], "%y%m%d")
        except ValueError:
            return False

        return True


class BaseApplication(QApplication):  # pylint:  disable=too-many-instance-attributes,too-many-public-methods

    DATABASE_CLEANUP_BATCH_SIZE = 250
    DATABASE_CLEANUP_RETRY_SECONDS = 10
    DATABASE_CLEANUP_CLOCK_CHECK_SECONDS = 60 * 60

    MACHINE_HEAD_INDEX_TO_NAME_MAP = {
        0: "A",
        1: "F",
        2: "B",
        3: "E",
        4: "C",
        5: "D",
        6: "G", }

    n_of_active_heads = 0

    db_session = None

    def __init__(self, main_window_class, settings, *args, **kwargs):

        logging.debug("settings:{}".format(settings))

        super().__init__(*args, **kwargs)

        self.settings = settings

        self.run_flag = True
        self.ui_path = UI_PATH
        self.keyboard_path = KEYBOARD_PATH
        self.ready_to_read_a_barcode = True

        # ~ self.__inner_loop_task_step = 0.02  # secs

        self.machine_head_dict = {}
        # Include configured heads before their asynchronous tasks exist.
        # None means that no current, usable status has been received.
        self._head_safety_states = {
            index: None
            for index, address in enumerate(settings.MACHINE_HEAD_IPADD_PORTS_LIST)
            if address
        }
        self._autorecovery_pending_heads = set()
        self._autorecovery_can_resume = False
        self.carousel_frozen = True
        self.ws_server = None

        self.__version = None
        # ~ self.__barcode_device = None
        self.__tasks = []
        self.__runners = []
        self.__jar_runners = {}

        self.__tasks_to_freeze = 0
        self.__modal_freeze_msgbox = None
        self._database_cleanup_future = None
        self._database_cleanup_executor = None
        self._database_cleanup_cancel_event = threading.Event()
        # Attention LEDs are shared across concurrent jar tasks and freeze flows.
        self._attention_led_requests = {}
        # Token dei refill in attesa di operatore: il suono di notifica parte
        # col primo e si spegne al rilascio dell'ultimo (o al timeout del setting).
        self._refill_alarm_tokens = set()

        self.chromium_wrapper = None
        self.restore_machine_helper = None

        self.shuttle_size_from_barcode_scanner = False
        self._shuttle_size_ready_evt = asyncio.Event()

        # CRX40/CRX60 deferred jar creation when both JIN and JA are occupied
        self._crx_ja_block_sequence_active = False
        self._crx_pending_barcode = None
        self._crx_sequence_watcher_task = None

        if self.settings.SQLITE_CONNECT_STRING:

            from alfa_CR6_backend.models import init_models  # pylint: disable=import-outside-toplevel

            self.db_session = init_models(self.settings.SQLITE_CONNECT_STRING)
            self._database_cleanup_executor = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="database-cleanup")

        self.__init_tasks()

        self.main_window = main_window_class()
        if hasattr(self.settings, "BYPASS_LOGIN") and self.settings.BYPASS_LOGIN:
            self.main_window.login_clicked()

        self.main_window.show_carousel_frozen(self.carousel_frozen)
        self._update_carousel_freeze_control()
        self.redis_publisher = RedisOrderPublisher()

    def __init_tasks(self):

        self.__tasks = [self.__create_inner_loop_task()]

        if self._database_cleanup_executor:
            self.__tasks.append(self.__database_cleanup_scheduler())

        if hasattr(self.settings, 'CHROMIUM_WRAPPER') and self.settings.CHROMIUM_WRAPPER:
            t = self.__create_chromium_wrapper_task()
            self.__tasks.append(t)

        t = self.__create_barcode_task()
        self.__tasks.append(t)

        t = self.__create_ws_server_task('0.0.0.0', 13000)
        self.__tasks.append(t)

        for head_index, item in enumerate(self.settings.MACHINE_HEAD_IPADD_PORTS_LIST):
            if item:
                ip_add, ws_port, http_port = item
                t = self.__create_machine_task(head_index, ip_add, ws_port, http_port)
                self.__tasks.append(t)
                self.n_of_active_heads += 1
            else:
                self.machine_head_dict[head_index] = None

        t = self._create_restore_machine_helper_task()
        self.__tasks.append(t)

    def __close_tasks(self,):

        self._database_cleanup_cancel_event.set()

        for m in self.machine_head_dict.values():
            if m:
                try:
                    asyncio.get_event_loop().run_until_complete(m.close())
                except Exception as e:  # pylint: disable=broad-except
                    self.handle_exception(e)

        for t in self.__runners[:] + [r["task"] for r in self.__jar_runners.values()]:
            try:
                t.cancel()

                async def _coro(_):
                    await _

                asyncio.get_event_loop().run_until_complete(_coro(t))
                # ~ asyncio.get_event_loop().run_until_complete(t.cancel())
            except asyncio.CancelledError:
                logging.info("%s has been canceled now.", t)

        self.__runners = []
        self.__jar_runners = {}

        if self._database_cleanup_executor:
            self._database_cleanup_executor.shutdown(wait=True)
            self._database_cleanup_executor = None

    async def _create_restore_machine_helper_task(self):
        try:
            self.restore_machine_helper = RestoreMachineHelper(parent=self)
            if self.restore_machine_helper.start_restore_mode():
                self.main_window.show_carousel_recovery_mode(True)
                self.ready_to_read_a_barcode = False
                self.freeze_carousel(True)
        except Exception:
            logging.error(traceback.print_exc())

    async def __create_chromium_wrapper_task(self):

        chromium_exe = self.settings.CHROMIUM_EXE
        path_to_extension_kb = self.settings.PATH_TO_EXTENSION_KB
        url_ = self.settings.WEBENGINE_CUSTOMER_URL

        self.chromium_wrapper = ChromiumWrapper()

        await self.chromium_wrapper.start(
            # ~ window_name="Sherwin-Williams",
            # ~ window_name="chromium",
            url=url_, opts='', chromium_exe=chromium_exe, path_to_extension_kb=path_to_extension_kb)

        while True:
            try:

                if self.chromium_wrapper.process.returncode is not None:
                    await self.chromium_wrapper.start(
                        url=url_, opts='', chromium_exe=chromium_exe, path_to_extension_kb=path_to_extension_kb)

                await asyncio.sleep(5.0)
            except Exception:                # pylint: disable=broad-except
                logging.error(traceback.format_exc())

    async def __barcode_reader_worker(
            self,
            identification_string: str,
            handler,
            accept_any_len=False,
            skip_alfa_validation=False
    ):
        while True:
            try:
                b = BarCodeReader(
                    handler,
                    identification_string,
                    exception_handler=self.handle_exception,
                    accept_any_len=accept_any_len,
                    skip_alfa_validation=skip_alfa_validation
                )
                logging.warning(f" #### created barcode reader ({identification_string}): {b} #### ")
                await b.run()
            except Exception:
                logging.error(traceback.format_exc())
            await asyncio.sleep(10)

    async def __create_barcode_task(self):

        file_path = '/tmp/share/container_env_variables.json'
        self.id_bc_pps = None
        self.id_bc_shuttle = None
        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                env_data = json.load(f) or {}
                self.id_bc_pps = env_data.get("BARCODE_READER_IDENTIFICATION_STRING")
                self.id_bc_shuttle = env_data.get("SHUTTLE_BARCODE_READER_IDENTIFICATION_STRING")
        except Exception:
            logging.warning(f"Failed to read barcode IDs from {file_path}. Falling back to settings.")

        if not self.id_bc_pps:
            self.id_bc_pps = os.getenv("BARCODE_READER_IDENTIFICATION_STRING")
            if not self.id_bc_pps and hasattr(self.settings, "BARCODE_READER_IDENTIFICATION_STRING"):
                self.id_bc_pps = self.settings.BARCODE_READER_IDENTIFICATION_STRING

        if not self.id_bc_shuttle and hasattr(self.settings, "SHUTTLE_BARCODE_READER_IDENTIFICATION_STRING"):
            self.id_bc_shuttle = self.settings.SHUTTLE_BARCODE_READER_IDENTIFICATION_STRING

        logging.warning(f"self.id_bc_pps -> {self.id_bc_pps}")
        logging.warning(f"self.id_bc_shuttle -> {self.id_bc_shuttle}")

        bcs = []
        if self.id_bc_pps and self.id_bc_pps != "DISABLED":
            bcs.append((self.id_bc_pps, self.on_barcode_read, False, False))
        if self.id_bc_shuttle and self.id_bc_shuttle != "DISABLED":
            self.shuttle_bc_ready_to_read_a_barcode = True
            bcs.append((self.id_bc_shuttle, self.on_shuttle_barcode_read, True, True))

        if not bcs:
            logging.warning(" #### no barcode readers configured (maybe CRX variant) #### ")
            return

        await asyncio.gather(*(
            self.__barcode_reader_worker(bc_id, bc_h, accept_any_len, skip_alfa_validation)
            for bc_id, bc_h, accept_any_len, skip_alfa_validation in bcs
        ))

    async def __create_inner_loop_task(self):

        timeout_ms = 100
        last_check_KCC_specific_gravity_lot_time = 0
        try:
            while self.run_flag:

                try:
                    if self.hasPendingEvents():
                        self.processEvents(QEventLoop.AllEvents, timeout_ms)
                        dt = 0
                    else:
                        dt = 0.05
                    await asyncio.sleep(dt)
                except Exception as e:  # pylint: disable=broad-except
                    self.handle_exception(e)

                try:
                    self.__check_jars_to_freeze()
                except Exception as e:  # pylint: disable=broad-except
                    self.handle_exception(e)

                if hasattr(self.settings, "DOWNLOAD_KCC_LOT_STEP") and self.settings.DOWNLOAD_KCC_LOT_STEP > 0:
                    if time.time() - last_check_KCC_specific_gravity_lot_time > self.settings.DOWNLOAD_KCC_LOT_STEP:
                        try:
                            last_check_KCC_specific_gravity_lot_time = time.time()
                            logging.warning(
                                f"last_check_KCC_specific_gravity_lot_time:{last_check_KCC_specific_gravity_lot_time}")
                            asyncio.ensure_future(download_KCC_specific_gravity_lot())

                        except Exception as e:  # pylint: disable=broad-except
                            self.handle_exception(e)

        except asyncio.CancelledError:
            pass
        except Exception as e:  # pylint: disable=broad-except
            self.handle_exception(e)

    def _database_cleanup_can_start(self):
        return (
            not self.__jar_runners
            and not getattr(self, "running_recovery_mode", False)
        )

    def _register_jar_runner(self, barcode, runner):
        self._database_cleanup_cancel_event.set()
        self.__jar_runners[barcode] = runner

    async def _wait_for_database_cleanup_date_change(self, last_check_date):
        logged_next_run = None
        while self.run_flag:
            current_date = time.strftime("%Y-%m-%d", time.localtime())
            if current_date != last_check_date:
                return True

            delay = seconds_until_next_local_midnight()
            next_run = time.strftime(
                "%Y-%m-%d %H:%M:%S %Z",
                time.localtime(time.time() + delay))
            if next_run != logged_next_run:
                logging.warning(
                    "next database cleanup scheduled at %s", next_run)
                logged_next_run = next_run

            await asyncio.sleep(max(
                1.0,
                min(delay, self.DATABASE_CLEANUP_CLOCK_CHECK_SECONDS),
            ))

        return False

    async def __database_cleanup_scheduler(self):
        try:
            last_check_date = None
            while self.run_flag:
                if last_check_date is None:
                    logging.warning(
                        "starting database cleanup catch-up check")
                else:
                    date_changed = await self._wait_for_database_cleanup_date_change(
                        last_check_date)
                    if not date_changed:
                        break
                    logging.warning(
                        "local date changed; starting database cleanup check")

                pending_limits = None
                waiting_for_machine = False
                while self.run_flag:
                    if not self._database_cleanup_can_start():
                        if not waiting_for_machine:
                            logging.warning(
                                "database cleanup waiting for jar "
                                "runners/recovery to stop")
                            waiting_for_machine = True
                        await asyncio.sleep(self.DATABASE_CLEANUP_RETRY_SECONDS)
                        continue

                    waiting_for_machine = False
                    if pending_limits is None:
                        table_limits = {
                            model_class.__tablename__: model_class.row_count_limt
                            for model_class in DATABASE_CLEANUP_MODELS
                        }
                        detector = partial(
                            detect_pending_tables,
                            self.settings.SQLITE_CONNECT_STRING,
                            table_limits,
                        )
                        try:
                            pending_limits = await asyncio.get_event_loop().run_in_executor(
                                self._database_cleanup_executor, detector)
                        except Exception:  # pylint: disable=broad-except
                            logging.error(
                                "database cleanup detection failed; retrying",
                                exc_info=True)
                            await asyncio.sleep(
                                self.DATABASE_CLEANUP_RETRY_SECONDS)
                            continue
                        if not pending_limits:
                            logging.info(
                                "database cleanup: no tables pending")
                            break
                        # Re-evaluate machine activity after the database read:
                        # a jar runner may have started while counting rows.
                        continue

                    self._database_cleanup_cancel_event.clear()
                    worker = partial(
                        cleanup_pending_database,
                        self.settings.SQLITE_CONNECT_STRING,
                        pending_limits,
                        self._database_cleanup_cancel_event,
                        self.DATABASE_CLEANUP_BATCH_SIZE,
                    )
                    self._database_cleanup_future = asyncio.get_event_loop().run_in_executor(
                        self._database_cleanup_executor, worker)
                    logging.warning(
                        "started database cleanup: %s",
                        sorted(pending_limits))
                    try:
                        result = await self._database_cleanup_future
                    except Exception:  # pylint: disable=broad-except
                        logging.error(
                            "database cleanup failed; retrying", exc_info=True)
                        await asyncio.sleep(
                            self.DATABASE_CLEANUP_RETRY_SECONDS)
                        continue
                    finally:
                        self._database_cleanup_future = None

                    for table_name in result["completed_tables"]:
                        pending_limits.pop(table_name, None)
                    logging.warning("database cleanup result: %s", result)

                    if pending_limits:
                        logging.info(
                            "database cleanup yielded; retrying when "
                            "the machine is stopped")
                        await asyncio.sleep(self.DATABASE_CLEANUP_RETRY_SECONDS)
                    else:
                        break

                if self.run_flag:
                    last_check_date = time.strftime(
                        "%Y-%m-%d", time.localtime())
        except asyncio.CancelledError:
            self._database_cleanup_cancel_event.set()
        except Exception:  # pylint: disable=broad-except
            logging.error("database cleanup scheduler failed", exc_info=True)

    async def __create_machine_task(self, head_index, ip_add, ws_port, http_port):

        m = MachineHead(
            head_index,
            ip_add,
            ws_port,
            http_port,
            ws_msg_handler=self.on_head_msg_received)

        self.machine_head_dict[head_index] = m
        while True:
            try:
                await m.run()
                logging.error(
                    "machine task terminated unexpectedly: %s; restarting", m
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # pylint: disable=broad-except
                logging.error(
                    "machine task failed: %s; restarting", m,
                    exc_info=True,
                )
            await asyncio.sleep(1)

    async def __create_ws_server_task(self, ws_server_addr, ws_server_port):

        self.ws_server = WsServer(self, ws_server_addr, ws_server_port)

    async def __jar_task(
            self, barcode, shuttle_size=None):  # pylint: disable=too-many-statements

        r = None
        jar = None
        try:

            await self.wait_for_carousel_not_frozen()

            cntr = 0
            while cntr < 3:
                cntr += 1
                if shuttle_size is None:
                    jar = await self.get_and_check_jar_from_barcode(barcode)
                else:
                    jar = await self.get_and_check_jar_from_barcode(
                        barcode, shuttle_size=shuttle_size)
                if not jar:
                    break

                self.__jar_runners[barcode]["jar"] = jar
                json_properties = json.loads(jar.json_properties)
                # ~ unavailable_pigments = json_properties["unavailable_pigments"]
                insufficient_pigments = json_properties["insufficient_pigments"]
                unknown_pigments = json_properties["unknown_pigments"]

                if jar.status in ["DONE", "ERROR"]:
                    break

                if insufficient_pigments or unknown_pigments:
                    self.main_window.show_barcode(jar.barcode, is_ok=False)
                    msg_ = ["barcode: {}\n"]
                    msg_args = (barcode,)

                    _refill_led_token = ("jar_refill", barcode, cntr)
                    _refill_led_heads = []
                    if insufficient_pigments and cntr <= 3:
                        fmt_insuff_pigmts = self.build_insufficient_pigments_infos(insufficient_pigments)
                        msg_.append("\npigments to be refilled before dispensing:{}. ({}/3)\n")
                        msg_args = msg_args + (fmt_insuff_pigmts, cntr,)
                        _refill_led_heads = [h for h in self.machine_head_dict.values() if h]
                    else:
                        cntr = 4

                    if unknown_pigments:
                        msg_.append("\npigments to be added by hand after dispensing:\n{}.")
                        msg_args = msg_args + (list(unknown_pigments.keys()),)
                        msg_.append("\nRemember to check the volume.\n")

                    _settings = import_settings()
                    skip_freeze = (
                        bool(unknown_pigments)
                        and not insufficient_pigments
                        and getattr(_settings, 'SKIP_FREEZE_ON_UNKNOWN_PIGMENTS', False)
                    )

                    if skip_freeze:
                        self.main_window.open_alert_dialog(
                            msg_args,
                            fmt=msg_,
                            show_cancel_btn=False,
                        )
                    else:
                        try:
                            self.request_attention_leds(
                                _refill_led_heads,
                                _refill_led_token,
                                reason=f"pigments to refill for barcode {barcode}",
                            )
                            await self.wait_for_carousel_not_frozen(
                                True,
                                message_args=msg_args,
                                message_fmt=msg_
                            )
                        finally:
                            self.release_attention_leds(
                                _refill_led_heads,
                                _refill_led_token,
                                reason=f"pigments refilled for barcode {barcode}",
                            )

                else:
                    self.main_window.show_barcode(jar.barcode, is_ok=True)
                    break

            if jar:
                self.__jar_runners[barcode]['frozen'] = False
                r = await self.execute_carousel_steps(self.n_of_active_heads, jar)
                logging.warning(f"r:{r}")

        except asyncio.CancelledError:
            logging.warning(f"cancelled: {barcode}")
            if jar:
                jar.order.update_status(self.db_session)
                self.db_session.commit()
                jar_data = jar.object_to_dict(include_relationship=2)
                self.redis_publisher.publish_messages(jar_data)
        except Exception as e:  # pylint: disable=broad-except
            if jar:
                jar.status = "ERROR"
                jar.description = traceback.format_exc()
                # ``jar.status`` viene assegnato direttamente per conservare
                # posizione e testa del punto di guasto. Manteniamo pero'
                # sincronizzato anche lo stato materializzato dell'ordine:
                # senza questo passaggio una latta ERROR lasciava l'ordine in
                # PROGRESS fino a un successivo aggiornamento accidentale.
                jar.order.update_status()
                self.db_session.commit()

            self.handle_exception(e)
            logging.error(traceback.format_exc())

    def __on_modal_freeze_msgbox_destroyed(self, *_args):
        self.__modal_freeze_msgbox = None

    def __enable_freeze_msgbox_buttons(self, flag_ok, flag_esc):
        # deferred (call_later) counterpart of enable_buttons: goes through
        # self.__modal_freeze_msgbox instead of capturing the bound method,
        # so a box destroyed in the meantime is a no-op, not a RuntimeError.
        if self.__modal_freeze_msgbox:
            self.__modal_freeze_msgbox.enable_buttons(flag_ok, flag_esc)

    def __check_jars_to_freeze(self):

        _tasks_to_freeze = []
        try:
            for k in list(self.__jar_runners.keys()):
                _runner = self.__jar_runners[k]
                _task = _runner["task"]
                if _task.done():
                    _task.cancel()
                    logging.warning("TASK DONE >> deleting:{}".format(_runner))
                    self.__jar_runners.pop(k)
                    _runner = None

                _flag = self.carousel_frozen
                _flag = _flag and _runner
                _flag = _flag and not _runner.get("frozen")
                _flag = _flag and _runner.get("jar")
                _flag = _flag and _runner["jar"].status and _runner["jar"].position
                _flag = _flag and 'ENTER' not in _runner["jar"].status
                _flag = _flag and 'OUT' not in _runner["jar"].status
                _flag = _flag and 'WAIT' not in _runner["jar"].position
                _flag = _flag and '_' not in _runner["jar"].position
                _flag = _flag and _task not in _tasks_to_freeze
                if _flag:
                    _tasks_to_freeze.append((_task, k))

            if (self._database_cleanup_future
                    and not self._database_cleanup_future.done()
                    and not self._database_cleanup_can_start()):
                self._database_cleanup_cancel_event.set()

            n = len(_tasks_to_freeze)
            if self.__tasks_to_freeze != n:
                self.__tasks_to_freeze = n
                # ~ logging.warning(f'__tasks_to_freeze:{self.__tasks_to_freeze}'
                # ~ f', {[(t.get_name(), k) for t, k in _tasks_to_freeze]}')

                if SHOW_PENDING_OPERATIONS_MODAL:
                    if self.__tasks_to_freeze:
                        msg = tr_("please, wait while finishing all pending operations ...")
                        msg += "\n{}".format([k for t, k in _tasks_to_freeze])

                        if not self.__modal_freeze_msgbox:
                            # auto_delete=False: this box is cached and reused across
                            # freeze cycles, it must survive the OK/Cancel clicks.
                            self.__modal_freeze_msgbox = ModalMessageBox(
                                parent=self.main_window, msg=msg, title="ALERT", auto_delete=False)
                            self.__modal_freeze_msgbox.move(self.__modal_freeze_msgbox.geometry().x(), 20)
                            # belt and braces: if anything ever destroys the C++ side,
                            # drop the reference so the box is recreated instead of
                            # raising RuntimeError on the dead sip wrapper.
                            self.__modal_freeze_msgbox.destroyed.connect(
                                self.__on_modal_freeze_msgbox_destroyed)
                        else:
                            self.__modal_freeze_msgbox.setText(f"\n\n{msg}\n\n")
                            self.__modal_freeze_msgbox.show()
                        self.__modal_freeze_msgbox.enable_buttons(False, False)

                        asyncio.get_event_loop().call_later(
                            10, partial(self.__enable_freeze_msgbox_buttons, False, True))

                    else:
                        if self.__modal_freeze_msgbox:
                            msg = "\n\n{}\n\n".format(tr_("all operations are paused"))
                            self.__modal_freeze_msgbox.setText(msg)
                    logging.warning(
                        f'self.__modal_freeze_msgbox:{self.__modal_freeze_msgbox}, __tasks_to_freeze:{self.__tasks_to_freeze}')

        except Exception as e:  # pylint: disable=broad-except
            self.handle_exception(e)
            logging.error(traceback.format_exc())

        finally:
            if (SHOW_PENDING_OPERATIONS_MODAL
                    and not _tasks_to_freeze
                    and self.__modal_freeze_msgbox):
                self.__modal_freeze_msgbox.enable_buttons(True, True)
                self.__modal_freeze_msgbox.close()

    async def get_and_check_jar_from_barcode(
            self, barcode, shuttle_size=None):  # pylint: disable=too-many-locals,too-many-branches

        logging.debug("barcode:{}".format(barcode))
        order_nr, index = decompile_barcode(barcode)
        logging.debug("order_nr:{}, index:{}".format(order_nr, index))

        jar = None
        error = None
        try:
            q = self.db_session.query(Jar).filter(Jar.index == index)
            # ~ q = q.filter(Jar.status != "DONE")
            # ~ q = q.filter(~Jar.status.in_(["DONE", "ERROR"]))
            q = q.join(Order).filter((Order.order_nr == order_nr))
            jar = q.one()
        except NoResultFound:
            jar = None
            error = f"NoResultFound looking for barcode:{barcode} (may be already DONE?)"
            logging.error(error)
            logging.error(traceback.format_exc())

        if jar:

            variant = (
                getattr(self, "machine_variant", None)
                or os.getenv('MACHINE_VARIANT')
            )
            physical_shuttle_reader = (
                self._uses_physical_shuttle_barcode_reader())
            if variant in ['CRX60', 'CRX40', 'CRX80']:
                jar_size = self.shuttle_size_from_barcode_scanner
                logging.debug("Using shuttle_size_from_barcode_scanner: %s", jar_size)
            elif physical_shuttle_reader:
                jar_size = shuttle_size
                logging.debug("Using captured SHUTTLE barcode size: %s", jar_size)
            else:
                A = self.get_machine_head_by_letter("A")
                await asyncio.sleep(0.5)
                jar_size = await A.get_stabilized_jar_size()

            if jar_size is None:
                jar = None
                args = (barcode, )
                if physical_shuttle_reader:
                    fmt = "barcode:{} cannot read can size from SHUTTLE barcode.\n"
                else:
                    fmt = "barcode:{} cannot read can size from microswitches.\n"
                self.main_window.open_alert_dialog(args, fmt=fmt, title="ERROR")
            else:

                if jar.status in ["DONE", "ERROR"]:
                    args, fmt = (barcode, tr_(jar.status)), "barcode:{} has status {}.\n"
                    self.main_window.open_alert_dialog(args, fmt=fmt, title="WARNING")

                package_size_list = []
                for m in [m_ for m_ in self.machine_head_dict.values() if m_]:
                    await m.update_tintometer_data()
                    logging.warning(f"{m.name}")

                    for s in [p["size"] for p in m.package_list]:
                        if s not in package_size_list:
                            package_size_list.append(s)

                package_size_list.sort()
                logging.warning(f"jar_size:{jar_size}, package_size_list:{package_size_list}")
                jar_volume = 0
                if variant in ['CRX60', 'CRX40', 'CRX80']:
                    jar_volume = self.shuttle_size_from_barcode_scanner
                elif physical_shuttle_reader:
                    jar_volume = jar_size
                else:
                    try:
                        p_idx = int(jar_size)
                        jar_volume = package_size_list[p_idx]
                    except IndexError:
                        args = ()
                        fmt = "The selected jar size is not recognised"
                        self.main_window.open_alert_dialog(args, fmt=fmt, title="ERROR")
                        logging.error(fmt)
                        return None

                self.update_jar_properties(jar)

                json_properties = json.loads(jar.json_properties)
                remaining_volume = json_properties["remaining_volume"]
                start_ingredient_volume_map = json_properties["start_ingredient_volume_map"]
                insufficient_pigments_map = json_properties["insufficient_pigments"]
                ingredients_total_vol = self.retrive_formula_total_vol(
                    start_ingredient_volume_map, insufficient_pigments_map)

                verified = False

                if jar_volume < ingredients_total_vol:
                    jar = None
                    args = (barcode, jar_volume, ingredients_total_vol)
                    fmt = [
                        "Jar volume not sufficient for barcode:{}.\nPlease, remove it.\n",
                        "Jar volume {}(cc) < Order volume {:.3f}(cc)."
                    ]
                    self.main_window.open_alert_dialog(args, fmt=fmt, title="ERROR")
                    msg_ = "".join(fmt).format(*args)
                    logging.error(msg_)
                    verified = True

                if not verified and jar_volume < remaining_volume:
                    jar = None
                    args = (barcode, jar_volume, remaining_volume)
                    fmt = [
                        "Jar volume not sufficient for barcode:{}.\nPlease, remove it.\n",
                        "{}(cc)<{:.3f}(cc)."
                    ]
                    self.main_window.open_alert_dialog(args, fmt=fmt, title="ERROR")
                    msg_ = "".join(fmt).format(*args)
                    logging.error(msg_)

        else:
            jar = None
            args, fmt = (barcode, ), "barcode:{} not found.\nPlease, remove it.\n"
            self.main_window.open_alert_dialog(args, fmt=fmt, title="WARNING")

        logging.warning(f"jar:{jar}")
        return jar

    def _uses_physical_shuttle_barcode_reader(self):
        variant = (
            getattr(self, "machine_variant", None)
            or os.getenv("MACHINE_VARIANT", "")
        )
        reader_id = str(getattr(self, "id_bc_shuttle", "") or "").strip()
        return (
            variant in ("CR4", "CR6")
            and bool(reader_id)
            and reader_id.upper() != "DISABLED"
        )

    def _reset_shuttle_barcode_cycle(self):
        if not self._uses_physical_shuttle_barcode_reader():
            return
        self.shuttle_size_from_barcode_scanner = False
        self._shuttle_size_ready_evt.clear()
        self.shuttle_bc_ready_to_read_a_barcode = True

    def _show_missing_shuttle_barcode_error(self, formula_barcode):
        self.shuttle_size_from_barcode_scanner = False
        self._shuttle_size_ready_evt.clear()
        self.shuttle_bc_ready_to_read_a_barcode = False
        self.ready_to_read_a_barcode = False

        def callback():
            self.shuttle_size_from_barcode_scanner = False
            self._shuttle_size_ready_evt.clear()
            self.shuttle_bc_ready_to_read_a_barcode = True
            self.ready_to_read_a_barcode = True

        self.main_window.show_barcode(
            tr_("Waiting for valid SHUTTLE barcode"), is_ok=False)
        self.main_window.open_alert_dialog(
            (),
            fmt="SHUTTLE BARCODE NOT READ",
            title="ERROR SHUTTLE BARCODE",
            show_cancel_btn=False,
            callback=callback,
        )

    async def _consume_shuttle_size_for_formula(self, formula_barcode):
        if not self._uses_physical_shuttle_barcode_reader():
            return None

        try:
            await asyncio.wait_for(
                self._shuttle_size_ready_evt.wait(),
                timeout=SHUTTLE_BARCODE_WAIT_TIMEOUT,
            )
        except asyncio.TimeoutError:
            logging.error(
                "No valid SHUTTLE barcode available for order barcode %s",
                formula_barcode,
            )
            # UNKNOWN/AMBIGUOUS already owns the visible popup and its re-arm
            # callback. Do not open a second dialog for the same read.
            if getattr(self, "shuttle_bc_ready_to_read_a_barcode", True):
                self._show_missing_shuttle_barcode_error(formula_barcode)
            return None

        shuttle_size = self.shuttle_size_from_barcode_scanner
        if not isinstance(shuttle_size, (int, float)) \
                or isinstance(shuttle_size, bool) or shuttle_size <= 0:
            self._show_missing_shuttle_barcode_error(formula_barcode)
            return None

        # Capture the value for this formula before clearing the shared slot.
        # The SHUTTLE reader stays disabled until JIN becomes empty, preventing
        # the same physical can from pre-loading the following formula.
        self.shuttle_size_from_barcode_scanner = False
        self._shuttle_size_ready_evt.clear()
        self.shuttle_bc_ready_to_read_a_barcode = False
        return shuttle_size

    async def on_barcode_read(self, barcode):  # pylint: disable=too-many-locals

        ret = None
        barcode = str(barcode)
        # ~ logging.warning(f" ###### barcode({type(barcode)}):{barcode}")

        if (getattr(self, 'barcode_read_blocked_on_refill', False)):
            logging.warning("BARCODE IGNORED: refill block is active")
            return None

        if not barcode or (not self.ready_to_read_a_barcode and not self._crx_ja_block_sequence_active):

            logging.debug("skipping barcode:%s", barcode)
            self.main_window.show_barcode(tr_("skipping barcode:{}").format(barcode), is_ok=False)
        elif self._crx_ja_block_sequence_active and self.machine_variant in ['CRX60', 'CRX40', 'CRX80']:
            self._crx_pending_barcode = str(barcode)
            return None

        else:

            try:

                logging.warning(f"self.shuttle_size_from_barcode_scanner -> {self.shuttle_size_from_barcode_scanner}")
                logging.warning(f"self.id_bc_shuttle -> {self.id_bc_shuttle}")

                self.main_window.show_barcode(barcode, is_ok=True)

                A = self.get_machine_head_by_letter("A")
                # ~ r = await A.wait_for_jar_photocells_status('JAR_INPUT_ROLLER_PHOTOCELL', on=True)
                status_levels_ = ["STANDBY"]
                if self.in_docker and self.machine_variant in ['CRX60', 'CRX40', 'CRX80']:
                    status_levels_ = ["STANDBY", "JAR_POSITIONING", "DISPENSING"]
                r = await A.wait_for_jar_photocells_and_status_lev(
                    "JAR_INPUT_ROLLER_PHOTOCELL", on=True,
                    status_levels=status_levels_, show_alert=False
                )
                if not r:
                    args, fmt = (barcode, ), "Condition not valid while reading barcode:{}"
                    self.main_window.open_alert_dialog(args, fmt=fmt)
                    logging.error(fmt.format(*args))
                    self.insert_db_document(
                        name="BARCODE_COND_NOT_VALID",
                        type="HEADS_SNAPSHOT",
                        json_properties=json.dumps(
                            {"barcode": barcode, "heads": self._get_heads_snapshot()},
                            ensure_ascii=False,
                        ),
                    )
                else:

                    self.ready_to_read_a_barcode = False

                    if barcode in self.__jar_runners:
                        args, fmt = (barcode, ), "{} already in progress!"
                        self.main_window.open_alert_dialog(
                            args, fmt=fmt, title="ERROR",
                            dedup_key=("barcode_in_progress", barcode),
                        )
                        self.main_window.show_barcode(barcode, is_ok=False)
                        self.ready_to_read_a_barcode = True
                    else:

                        if self.carousel_frozen:
                            logging.warning(f'carousel is frozen({self.carousel_frozen}) - returning from on_barcode_read ..')
                            self.ready_to_read_a_barcode = True
                            return

                        if self.machine_variant not in ['CRX60', 'CRX40', 'CRX80']:
                            shuttle_size = None
                            if self._uses_physical_shuttle_barcode_reader():
                                shuttle_size = await self._consume_shuttle_size_for_formula(
                                    barcode)
                                if shuttle_size is None:
                                    return None

                            t = self.__jar_task(
                                barcode, shuttle_size=shuttle_size)
                            self._register_jar_runner(barcode, {
                                "task": asyncio.ensure_future(t),
                                "frozen": True
                            })

                            self.main_window.show_barcode(barcode, is_ok=True)
                            logging.warning(" NEW JAR TASK({}) barcode:{}".format(len(self.__jar_runners), barcode))
                            ret = barcode
                            logging.warning(f"__jar_runners: {self.__jar_runners}")

                        else:

                            A = self.get_machine_head_by_letter("A")
                            loop = asyncio.get_event_loop()
                            jin = bool(A.jar_photocells_status.get("JAR_INPUT_ROLLER_PHOTOCELL", 0))
                            ja  = bool(A.jar_photocells_status.get("JAR_DISPENSING_POSITION_PHOTOCELL", 0))

                            if jin and ja:
                                self._crx_pending_barcode = barcode
                                if not self._crx_ja_block_sequence_active:
                                    self._crx_ja_block_sequence_active = True
                                    free_timer_started = None
                                    while True:
                                        jin = bool(A.jar_photocells_status.get("JAR_INPUT_ROLLER_PHOTOCELL", 0))
                                        ja  = bool(A.jar_photocells_status.get("JAR_DISPENSING_POSITION_PHOTOCELL", 0))

                                        if jin and ja:
                                            free_timer_started = None
                                            await asyncio.sleep(0.1)
                                            continue
                                        elif not ja and jin:
                                            bc = self._crx_pending_barcode or barcode
                                            t = self.__jar_task(bc)
                                            self._register_jar_runner(bc, {
                                                "task": asyncio.ensure_future(t),
                                                "frozen": True
                                            })
                                            self.main_window.show_barcode(bc, is_ok=True)
                                            logging.warning(" NEW JAR TASK({}) barcode:{}".format(len(self.__jar_runners), bc))
                                            ret = bc
                                            logging.warning(f"__jar_runners: {self.__jar_runners}")
                                            break
                                        elif ja and not jin:
                                            if free_timer_started is None:
                                                free_timer_started = loop.time()
                                            elif loop.time() - free_timer_started >= 2.0:
                                                logging.warning("CRX60/CRX40: JIN freed >2s while JA occupied -> exit without creating runner")
                                                break
                                        else:
                                            free_timer_started = None
                                        await asyncio.sleep(0.1)
                                    self._crx_pending_barcode = None
                                    self._crx_ja_block_sequence_active = False
                                else:
                                    logging.debug("CRX60/CRX40: JA+JIN busy; updated pending barcode, watcher already active")

                            elif not ja and jin:
                                bc = self._crx_pending_barcode or barcode
                                t = self.__jar_task(bc)
                                self._register_jar_runner(bc, {
                                    "task": asyncio.ensure_future(t),
                                    "frozen": True
                                })
                                self.main_window.show_barcode(bc, is_ok=True)
                                logging.warning(" NEW JAR TASK({}) barcode:{}".format(len(self.__jar_runners), bc))
                                ret = bc
                                logging.warning(f"__jar_runners: {self.__jar_runners}")
                                self._crx_pending_barcode = None
                                self._crx_ja_block_sequence_active = False

                            elif ja and not jin:
                                free_timer_started = loop.time()
                                while True:
                                    jin = bool(A.jar_photocells_status.get("JAR_INPUT_ROLLER_PHOTOCELL", 0))
                                    ja  = bool(A.jar_photocells_status.get("JAR_DISPENSING_POSITION_PHOTOCELL", 0))
                                    if ja and not jin:
                                        if loop.time() - free_timer_started >= 2.0:
                                            logging.warning("CRX60/CRX40: JIN freed >2s while JA occupied -> exit without creating runner")
                                            break
                                    else:
                                        break
                                    await asyncio.sleep(0.1)
                            else:
                                pass

            except Exception as e:  # pylint: disable=broad-except
                self.handle_exception(e)

        return ret

    async def on_shuttle_barcode_read(self, barcode: str):
        """
        Handle barcode coming from the SHUTTLE_BARCODE_READER to set jar size.
        """
        try:

            if getattr(self, "barcode_read_blocked_on_refill", False):
                return None

            if not getattr(self, "shuttle_bc_ready_to_read_a_barcode", False):
                return None

            barcode = (barcode or "").strip()
            if not barcode:
                return None

            variant = os.getenv('MACHINE_VARIANT')
            if variant in ['CRX60', 'CRX40', 'CRX80']:
                # TODO - shutdown the BarCodeReader instance (eg device ungrab)
                return None

            logging.warning(f"[SHUTTLE] barcode :: '{barcode}'")

            key = normalize_shuttle_barcode_label_text(barcode)
            if key is None:
                logging.warning(
                    f"[SHUTTLE] invalid format, discarded: '{barcode}'")
                return None

            A = self.get_machine_head_by_letter("A")
            try:
                ret = await A.call_api_rest("apiV1/package", "GET", {}, 1.5)
                if not ret or ret.get("objects") is None:
                    logging.error("SECOND READER: cannot retrieve packages data")
                    # Non lasciare valida una misura proveniente da una lettura
                    # precedente quando la testa non e' in grado di confermare
                    # il nuovo barcode shuttle.
                    self.shuttle_size_from_barcode_scanner = False
                    self._shuttle_size_ready_evt.clear()
                    return None
                packages = ret.get("objects", [])
                size_map, duplicate_labels = build_shuttle_barcode_size_map(
                    packages)
                if key in size_map:
                    self.shuttle_size_from_barcode_scanner = size_map[key]
                    logging.warning(f"SECOND READER: shuttle '{key}' -> size {size_map[key]}")
                    self._shuttle_size_ready_evt.set()
                    self.shuttle_bc_ready_to_read_a_barcode = False
                    # Feedback to UI
                    # self.main_window.show_barcode(f"SHUTTLE: {key} -> {size_map[key]}", is_ok=True)
                    # return key
                else:
                    if key in duplicate_labels:
                        logging.error(
                            "SHUTTLE BARCODE READER: ambiguous label '%s'", key)
                        error_format = "AMBIGUOUS SHUTTLE BARCODE: {}"
                        error_title = "ERROR"
                    else:
                        logging.warning(
                            f"SHUTTLE BARCODE READER: unknown shuttle '{key}'")
                        error_format = "UNKNOWN SHUTTLE: {}"
                        error_title = "WARNING"
                    self.shuttle_size_from_barcode_scanner = False
                    self._shuttle_size_ready_evt.clear()
                    def callback():
                        self.shuttle_bc_ready_to_read_a_barcode = True
                        self.ready_to_read_a_barcode = True
                    self.main_window.open_alert_dialog(
                        (key,),
                        fmt=error_format,
                        title=error_title,
                        show_cancel_btn=False,
                        callback=callback
                    )
                    self.shuttle_bc_ready_to_read_a_barcode = False
                    self.ready_to_read_a_barcode = False
                    return None
            except Exception as e:  # pylint: disable=broad-except
                logging.error(f"SECOND READER: unexpected error: {e}")
                self.shuttle_size_from_barcode_scanner = False
                self._shuttle_size_ready_evt.clear()
                return None
        except Exception as e:  # pylint: disable=broad-except
            self.handle_exception(e)
            return None

    async def on_head_msg_received(self, head_index, msg_dict):

        if msg_dict.get("type") == "device:machine:status":           # pylint: disable=too-many-nested-blocks
            status = msg_dict.get("value")
            if status is not None:
                status = dict(status)
                self.main_window.update_status_data(head_index, status)

                ret = await self.ws_server.broadcast_msg(f'{msg_dict["type"]}_{head_index}', msg_dict["value"])
                logging.debug("ret:{}".format(ret))
                self.ws_server.refresh_can_list()

                # ~ if head_index == 0:
                    # ~ if status.get('status_level') == 'ALARM' and status.get('error_code') == 10:
                        # ~ for m in self.machine_head_dict.values():
                            # ~ if m and m.index != 0:
                                # ~ await m.send_command(cmd_name="ABORT", params={})

        elif msg_dict.get("type") == "answer":
            answer = msg_dict.get("value")
            self.main_window.debug_page.add_answer(head_index, answer)

        elif msg_dict.get("type") == "expired_products":
            self.main_window.home_page.update_expired_products(head_index)

        elif msg_dict.get("type") == "table_belt_health":
            self.main_window.home_page.update_table_belt_health(head_index)

    def get_version(self):

        if not self.__version:
            self.__version = get_version()
        return self.__version

    def run_forever(self):

        QApplication.instance().insert_db_event(
            name='START',
            level="INFO",
            severity='',
            source="BaseApplication.run_forever",
            description=tr_("started application"))

        self.main_window.show()

        try:

            self.__runners = [asyncio.ensure_future(t) for t in self.__tasks]
            asyncio.get_event_loop().run_forever()

        except KeyboardInterrupt:
            pass

        except Exception as e:  # pylint: disable=broad-except
            self.handle_exception(e)

        finally:

            self.__close_tasks()

        asyncio.get_event_loop().stop()
        asyncio.get_event_loop().run_until_complete(
            asyncio.get_event_loop().shutdown_asyncgens()
        )
        asyncio.get_event_loop().close()

    def do_fill_unknown_pigment_list(self, order):

        _properties = json.loads(order.json_properties)

        _available_pigments = self.get_available_pigments()
        _available_pigment_names = list(_available_pigments.keys())
        _unknown_pigments = {}
        for _item in _properties.get("ingredients", []):
            pigment_name = _item.get("pigment_name")
            weight = _item.get("weight(g)")
            if pigment_name not in _available_pigment_names and pigment_name and weight:
                _unknown_pigments[pigment_name] = float(weight)
        _properties["unknown_pigments"] = _unknown_pigments

        order.json_properties = json.dumps(_properties, indent=2)

        # ~ logging.warning(f"order.json_properties:{order.json_properties}")

    def _do_create_order( # pylint: disable=too-many-arguments
        self, properties, description, n_of_jars, file_name=None, silent=False):

        order = None
        if self.db_session:
            try:

                if (getattr(self.settings, 'MERGE_DUPLICATE_ORDER_INGREDIENTS', False)
                        and properties.get('ingredients')):
                    ingredients = {}
                    weights = {}
                    for ingredient in properties['ingredients']:
                        name = ingredient['pigment_name']
                        weight = Decimal(str(ingredient['weight(g)']))
                        if name not in ingredients:
                            ingredients[name] = dict(ingredient)
                            weights[name] = weight
                        else:
                            # Sum decimal grams without rounding each addition.
                            weights[name] += weight
                            ingredients[name]['weight(g)'] = float(weights[name])
                    # Keep the caller's recipe and the original file unchanged.
                    properties = dict(properties, ingredients=list(ingredients.values()))

                name_list = [i["pigment_name"] for i in properties.get('ingredients', [])]
                assert len(name_list) == len(set(name_list)), tr_("duplicated name in ingredient list")

                try:
                    order = Order(
                        json_properties=json.dumps(properties, indent=2),
                        description=description, file_name=file_name)

                    if order:
                        self.do_fill_unknown_pigment_list(order)

                        self.db_session.add(order)
                        for j in range(1, n_of_jars + 1):
                            jar = Jar(order=order, index=j, size=0)
                            self.db_session.add(jar)
                        order.update_status()
                        order.update_deleted()
                        self.db_session.commit()

                except Exception as e:  # pylint: disable=broad-except
                    order = None
                    self.db_session.rollback()
                    if silent:
                        logging.error(traceback.format_exc())
                    else:
                        self.handle_exception(e)

            except Exception as e:  # pylint: disable=broad-except
                order = None
                self.db_session.rollback()
                if silent:
                    logging.error(traceback.format_exc())
                else:
                    self.handle_exception(e)

        return order

    def clone_order(self, order_nr, n_of_jars=0):

        cloned_order = None

        try:
            order = QApplication.instance().db_session.query(Order).filter(Order.order_nr == order_nr).one()
            properties = json.loads(order.json_properties)
            cloned_order = self._do_create_order(properties, order.description, n_of_jars)
        except Exception as e:  # pylint: disable=broad-except
            self.handle_exception(e)

        return cloned_order

    def create_new_order(self, n_of_jars=0):

        return self._do_create_order({}, "", n_of_jars)

    def create_orders_from_file(self, path_to_file=None, n_of_jars=0, silent=False):

        order_list = []
        try:

            _parser = OrderParser(exception_handler=self.handle_exception)
            # ~ properties = _parser.parse(path_to_file)
            # ~ properties_list = properties if isinstance(properties, list) else [properties, ]
            properties_list = _parser.parse(path_to_file)

            for properties in properties_list:
                description = ""
                if properties.get('batchId'):
                    description = properties['batchId']

                file_name = properties.get("meta", {}).get("file name")

                if not properties['meta'].get('error'):
                    order = self._do_create_order(properties, description, n_of_jars, file_name=file_name, silent=silent)
                    order_list.append(order)

        except Exception as e:  # pylint: disable=broad-except
            if silent:
                logging.error(traceback.format_exc())
            else:
                self.handle_exception(e)

        logging.warning(f"path_to_file:{path_to_file}, n_of_jars:{n_of_jars}, order_list:{order_list}.")

        return order_list

    def run_a_coroutine_helper(self, coroutine_name, *args, **kwargs):
        logging.warning(
            f"coroutine_name:{coroutine_name}, args:{args}, kwargs:{kwargs}"
        )
        try:
            _coroutine = getattr(self, coroutine_name)
            _future = _coroutine(*args, **kwargs)
            asyncio.ensure_future(_future)
            logging.warning(f"coroutine_name:{coroutine_name}, _future:{_future}")

        except Exception as e:  # pylint: disable=broad-except
            self.handle_exception(e)

    # ~ def insert_db_event(self, name="", level="ERROR", severity="", source="", description=""):   # pylint: disable=too-many-arguments
    def insert_db_event(self, **args):

        try:
            evt = Event(**args)
            self.db_session.add(evt)
            self.db_session.commit()
        except BaseException:  # pylint: disable=broad-except
            logging.error(traceback.format_exc())
            self.db_session.rollback()

    def _get_heads_snapshot(self):
        return {
            str(k): {
                "status": m.status if m is not None else None,
                "jar_photocells_status": m.jar_photocells_status if m is not None else None,
                "photocells_status": m.photocells_status if m is not None else None,
            }
            for k, m in self.machine_head_dict.items()
        }

    def insert_db_document(self, **args):

        try:
            doc = Document(**args)
            self.db_session.add(doc)
            self.db_session.commit()
        except BaseException:  # pylint: disable=broad-except
            logging.error(traceback.format_exc())
            self.db_session.rollback()

    def handle_exception(self, e):  # pylint:  disable=no-self-use

        if isinstance(e, asyncio.CancelledError):
            logging.warning("application task cancelled", exc_info=True)
            raise  # pylint:  disable=misplaced-bare-raise

        self.main_window.open_alert_dialog(f"{e}", title="ERROR", visibility=0)
        logging.error(traceback.format_exc())

    def toggle_freeze_carousel(self):

        return self.freeze_carousel(not self.carousel_frozen)

    def update_head_safety(self, head_index, status_level=None):
        """Resume only after every overlapping recovery succeeds in STANDBY."""
        previous = self._head_safety_states[head_index]
        self._head_safety_states[head_index] = status_level
        if previous != status_level:
            # Freeze on a new hazard, not on every repeated status. This keeps
            # the explicit Debug override effective until another hazard occurs.
            if status_level == "AUTORECOVERY":
                if not self._autorecovery_pending_heads:
                    self._autorecovery_can_resume = (
                        not self.carousel_frozen
                        and all(level not in (None, "ALARM")
                                for level in self._head_safety_states.values()))
                    # Include heads still recovering after a Debug override.
                    self._autorecovery_pending_heads.update(
                        index for index, level in self._head_safety_states.items()
                        if level == "AUTORECOVERY")
                self._autorecovery_pending_heads.add(head_index)
                self.freeze_carousel(True, autorecovery=True)
            elif status_level is None:
                self.freeze_carousel(True)
            elif status_level == "ALARM":
                # Remember failures even if the alarm clears before a peer ends.
                self._autorecovery_can_resume = False

            if status_level in ("STANDBY", "ALARM"):
                self._autorecovery_pending_heads.discard(head_index)

            if not self._autorecovery_pending_heads and self._autorecovery_can_resume:
                self._autorecovery_can_resume = False
                self.freeze_carousel(False)
            self._update_carousel_freeze_control()

    def get_carousel_unlock_block_reason(self):
        recovering = []
        unverified = []
        for index, level in self._head_safety_states.items():
            name = self.MACHINE_HEAD_INDEX_TO_NAME_MAP[index]
            if level == "AUTORECOVERY":
                recovering.append(name)
            elif level is None:
                unverified.append(name)

        messages = []
        if recovering:
            messages.append(tr_("Automatic recovery in progress: heads {}.").format(
                ", ".join(recovering)))
        if unverified:
            messages.append(tr_("Unlock unavailable: head status not verified ({}).").format(
                ", ".join(unverified)))
        return "\n".join(messages)

    def _update_carousel_freeze_control(self):
        # While running, the Home control can be used to pause the carousel.
        reason = self.get_carousel_unlock_block_reason() if self.carousel_frozen else ""
        self.main_window.set_carousel_freeze_control_enabled(not reason, reason)

    def close_modal_freeze_msgbox(self):

        if self.__modal_freeze_msgbox:
            self.__modal_freeze_msgbox.close()

    def freeze_carousel(self, flag, *, force=False, autorecovery=False):

        if not flag and not force and self.get_carousel_unlock_block_reason():
            self._update_carousel_freeze_control()
            return False

        if not flag:
            # An accepted unlock (including Debug) clears recovery bookkeeping.
            self._autorecovery_pending_heads.clear()
            self._autorecovery_can_resume = False
        elif not autorecovery:
            # A manual pause, refill or independent fault must survive recovery.
            self._autorecovery_can_resume = False

        if self.carousel_frozen != flag:
            self.carousel_frozen = flag
            if flag:
                logging.error(f"self.carousel_frozen:{self.carousel_frozen}")
            else:
                logging.warning(f"self.carousel_frozen:{self.carousel_frozen}")
            self.main_window.show_carousel_frozen(self.carousel_frozen)
            self._update_carousel_freeze_control()

        if not self.carousel_frozen and self.__modal_freeze_msgbox:
            self.__modal_freeze_msgbox.enable_buttons(True, True)
            self.__modal_freeze_msgbox.close()

        if self.main_window.debug_page:
            self.main_window.debug_page.update_status()

        if self.ws_server is not None:
            t = self.ws_server.broadcast_msg("", None)
            asyncio.ensure_future(t)

        return True

    async def stop_all(self):

        for m in self.machine_head_dict.values():
            if m:
                await m.can_movement()

        # ~ await self.get_machine_head_by_letter("A").can_movement()
        # ~ await self.get_machine_head_by_letter("B").can_movement()
        # ~ await self.get_machine_head_by_letter("C").can_movement()
        # ~ await self.get_machine_head_by_letter("D").can_movement()
        # ~ await self.get_machine_head_by_letter("E").can_movement()
        # ~ await self.get_machine_head_by_letter("F").can_movement()

    def ask_for_refill(self, head_index):

        name = self.MACHINE_HEAD_INDEX_TO_NAME_MAP[head_index]
        msg = f"freezing carousel for refill of head {name}"
        logging.warning(msg)

        args, fmt = (name, ), "freezing carousel for refill of head {}"
        self.main_window.open_alert_dialog(args, fmt=fmt, title="INFO")
        logging.warning(fmt.format(*args))

        self.freeze_carousel(True)

    def show_reserve(self, head_index, flag):
        self.main_window.show_reserve(head_index, flag)

    def _del_entering_jar(self, entering_jar, kode):

        logging.warning(f'kode --> {kode}')
        if entering_jar.get('jar'):
            if entering_jar["jar"].status not in ["ERROR", "DONE"]:
                logging.warning(f'CHANGING STATUS OF JAF {kode}')
                entering_jar["jar"].status = "NEW"
            entering_jar["jar"].position = "_"
            entering_jar["jar"].machine_head = None
            self.db_session.commit()

        entering_jar_order = entering_jar["jar"].order
        if entering_jar_order:
            logging.warning(f'entering_jar_order status: {entering_jar_order.status}')
            order_updated_status = entering_jar_order.update_status(self.db_session)
            logging.warning(f'updated entering_jar_order status: {order_updated_status}')

        logging.warning(f'cancelling:{entering_jar["task"]}')
        # The movement's finally releases only this task's blink request.
        r = entering_jar["task"].cancel()
        logging.warning(f"cancelled. r:{r}")

        logging.warning(f"deleting:{entering_jar}")
        del entering_jar
        logging.warning(f"deleted:{kode}")

        self.ws_server.refresh_can_list()

    def delete_entering_jar(self):

        logging.warning(' *** ')

        try:

            for k in list(self.__jar_runners.keys()):

                j = self.__jar_runners[k]

                logging.warning(f'iscurrent:{j["task"] is asyncio.current_task()}, k:{k}, status:{j["jar"].status}, position:{j["jar"].position}.')

                if j["jar"].position in ["IN", "IN_A", "A"]:
                    self._del_entering_jar(j, k)
                    continue

        except Exception as e:  # pylint: disable=broad-except

            self.handle_exception(e)

    def delete_jar_runner(self, barcode):

        try:

            barcode = str(barcode)

            if self.__jar_runners.get(barcode):

                j = self.__jar_runners.pop(barcode)

                jar = j["jar"]
                jar.status = "ERROR"
                jar.position = "REMOVED"
                jar.machine_head = None
                self.db_session.commit()

                logging.warning(f'cancelling:{j["task"]}')
                # The movement's finally releases only this task's blink request.
                r = j["task"].cancel()
                logging.warning(f"cancelled. r:{r}")

                logging.warning(f"deleting:{j}")
                del j
                logging.warning(f"deleted:{barcode}")

                if self.restore_machine_helper:
                    self.restore_machine_helper.remove_jar_data(barcode)

                self.ws_server.refresh_can_list()

        except Exception as e:  # pylint: disable=broad-except

            self.handle_exception(e)



    def get_jar_runners(self):

        return {k: j for k, j in self.__jar_runners.items() if j and j.get('jar')}

    def _can_send_led_command(self, head):
        if not os.getenv("IN_DOCKER", False) in ['1', 'true']:
            return False
        fw_ver = head.status.get('application_fw_version', '')
        try:
            patch = int(fw_ver.split('.')[2], 16)
            return patch >= 34
        except (IndexError, ValueError):
            return False

    @staticmethod
    def _get_attention_led_key(head):
        return head and head.name

    def _send_attention_led_command(self, head, action, reason=None, require_capability=True):
        if not head:
            return False
        if require_capability and not self._can_send_led_command(head):
            return False

        if head.status.get("status_level") == "RESET":
            logging.warning(f"{head.name} - SET_ATTENTION_REQUEST_STATUS -> {action} skipped (head in RESET)")
            return False

        if reason:
            logging.warning(f"{head.name} - SET_ATTENTION_REQUEST_STATUS -> {action} ({reason})")
        else:
            logging.warning(f"{head.name} - SET_ATTENTION_REQUEST_STATUS -> {action}")

        asyncio.ensure_future(
            head.send_command(
                "SET_ATTENTION_REQUEST_STATUS",
                {"Action": action}))
        return True

    def request_attention_led(self, head, token, reason=None):
        if not head or not self._can_send_led_command(head):
            return False

        head_key = self._get_attention_led_key(head)
        requests = self._attention_led_requests.setdefault(head_key, {})
        if token in requests:
            return True

        should_turn_on = not requests
        requests[token] = reason
        if should_turn_on:
            self._send_attention_led_command(head, 1, reason=reason)

        return True

    def release_attention_led(self, head, token, reason=None):
        if not head:
            return False

        head_key = self._get_attention_led_key(head)
        requests = self._attention_led_requests.get(head_key)
        if not requests or token not in requests:
            return False

        requests.pop(token, None)
        if requests:
            return True

        self._attention_led_requests.pop(head_key, None)
        self._send_attention_led_command(head, 0, reason=reason, require_capability=False)
        return True

    def request_attention_leds(self, heads, token, reason=None):
        for head in heads:
            self.request_attention_led(head, token, reason=reason)
        # notifica acustica refill: stessa semantica dei led di attenzione
        # (usata solo dai due flussi refill: check all'ingresso e dispense_step);
        # ogni nuovo token ri-arma anche il timeout del setting
        if heads:
            self._refill_alarm_tokens.add(token)
            play_refill_alarm()

    def release_attention_leds(self, heads, token, reason=None):
        for head in heads:
            self.release_attention_led(head, token, reason=reason)
        if token in self._refill_alarm_tokens:
            self._refill_alarm_tokens.discard(token)
            if not self._refill_alarm_tokens:
                stop_refill_alarm()

    async def wait_for_carousel_not_frozen(
            self, freeze=False, message_args=(), message_fmt=None,
            visibility=1, show_cancel_btn=True, extra_properties=None,
            error_head=None, dest_head=None
    ):  # pylint: disable=too-many-statements

        _error_led_token = object()
        _dest_led_token = object()
        _error_led_claimed = False
        _dest_led_claimed = False
        _runner = None

        try:
            if freeze:
                already_frozen = self.carousel_frozen

                _error_led_claimed = self.request_attention_led(
                    error_head,
                    _error_led_token,
                    reason="carousel frozen"
                )
                _dest_led_claimed = self.request_attention_led(
                    dest_head,
                    _dest_led_token,
                    reason="carousel frozen"
                )

                self.freeze_carousel(True)
                # A new failure still needs its own message during an existing
                # pause. Acknowledging it must not release the earlier alarm.
                self.main_window.open_frozen_dialog(
                    message_args,
                    message_fmt=message_fmt,
                    visibility=visibility,
                    show_cancel_btn=show_cancel_btn,
                    extra_properties=extra_properties,
                    force_explicit_restart=already_frozen,
                )

            if self.carousel_frozen:
                _t = asyncio.current_task()
                for v in self.__jar_runners.values():
                    if _t is v.get('task'):
                        _runner = v
                        _runner['frozen'] = True
                        break

            while self.carousel_frozen:
                await asyncio.sleep(0.2)
        finally:
            if _error_led_claimed:
                self.release_attention_led(
                    error_head,
                    _error_led_token,
                    reason="carousel resumed"
                )
            if _dest_led_claimed:
                self.release_attention_led(
                    dest_head,
                    _dest_led_token,
                    reason="carousel resumed"
                )

            if _runner:
                _runner['frozen'] = False

    def update_jar_properties(self, jar, dispense_not_successful=False):  # pylint: disable=too-many-locals, too-many-branches, too-many-statements

        jar_json_properties = json.loads(jar.json_properties)
        order_json_properties = json.loads(jar.order.json_properties)

        order_ingredients = jar_json_properties.get('order_ingredients')
        if order_ingredients is None:
            order_ingredients = order_json_properties.get('ingredients', [])
            jar_json_properties["order_ingredients"] = order_ingredients

        dispensed_quantities_gr = jar_json_properties.get('dispensed_quantities_gr', {})
        visited_head_names = jar_json_properties.get("visited_head_names", [])
        old_insufficient_pigments = jar_json_properties.get("insufficient_pigments", {})

        ingredient_volume_map = {}
        insufficient_pigments = {}
        unknown_pigments = {}
        remaining_volume = 0
        for i in order_ingredients:               # pylint: disable=too-many-nested-blocks
            pigment_name = i["pigment_name"]
            dispensed_quantity_gr = dispensed_quantities_gr.get(pigment_name, 0)
            requested_quantity_gr = float(i["weight(g)"]) - dispensed_quantity_gr

            if requested_quantity_gr < EPSILON:
                continue

            ingredient_volume_map[pigment_name] = {}

            requested_quantity_gr, remaining_volume = self._build_ingredient_volume_map_helper(
                ingredient_volume_map, visited_head_names, pigment_name,
                requested_quantity_gr, remaining_volume, dispense_not_successful)

            if ingredient_volume_map[pigment_name] and requested_quantity_gr > EPSILON:
                # ~ the ingredient is known but not sufficiently available
                insufficient_pigments[pigment_name] = float(i["weight(g)"]) - dispensed_quantity_gr
                ingredient_volume_map.pop(pigment_name)

            if ingredient_volume_map.get(pigment_name) is not None and not ingredient_volume_map[pigment_name]:
                if old_insufficient_pigments.get(pigment_name):
                    insufficient_pigments[pigment_name] = old_insufficient_pigments[pigment_name]
                else:
                    # ~ the ingredient is not known
                    unknown_pigments[pigment_name] = requested_quantity_gr
                ingredient_volume_map.pop(pigment_name)

        for k in list(ingredient_volume_map.keys()):
            if not ingredient_volume_map[k]:
                ingredient_volume_map.pop(k)

        if jar_json_properties.get("start_ingredient_volume_map") is None:
            jar_json_properties["start_ingredient_volume_map"] = ingredient_volume_map

        jar_json_properties["ingredient_volume_map"] = ingredient_volume_map
        jar_json_properties["insufficient_pigments"] = insufficient_pigments
        jar_json_properties["unknown_pigments"] = unknown_pigments
        jar_json_properties["remaining_volume"] = round(remaining_volume, 4)
        jar.json_properties = json.dumps(jar_json_properties, indent=2)

        d1 = order_json_properties.get("unknown_pigments", {})
        d2 = jar_json_properties.get("unknown_pigments", {})
        _diff = get_dict_diff(d1, d2)
        if _diff:
            args = (jar.barcode, _diff)
            fmt = "{}\n pigments in machine db have changed, check can label. diff:{}\n"
            self.main_window.open_alert_dialog(args, fmt=fmt, title="ALERT")

        self.db_session.commit()

    def update_jar_position(self, jar, machine_head=None, status=None, pos=None, recovery_pos=None):

        if jar is not None: # pylint: disable=too-many-nested-blocks
            for m in self.machine_head_dict.values():
                if m:
                    if m == machine_head:
                        if jar.barcode not in m.owned_barcodes:
                            m.owned_barcodes.append(jar.barcode)
                    else:
                        if jar.barcode in m.owned_barcodes:
                            m.owned_barcodes.remove(jar.barcode)

            m_name = machine_head.name[0] if machine_head else None
            logging.warning(f"jar:{jar}, machine_head:{m_name}, status:{status}, pos:{pos}")
            try:
                if pos is not None:
                    for j in self.__jar_runners.values():
                        if j.get("jar"):
                            if pos == j["jar"].position and jar.barcode != j["jar"].barcode:
                                raise Exception(tr_("duplicate {} in jar position list!").format(pos))

                if jar.status == "ERROR":
                    status = "ERROR"
                elif jar.status == "DONE":
                    status = "DONE"

                jar.update_live(machine_head=machine_head, status=status, pos=pos, t0=time.time())

                self.db_session.commit()

                if jar.status in {"ERROR", "DONE"}:
                    jar_data = jar.object_to_dict(include_relationship=2)
                    self.redis_publisher.publish_messages(jar_data)

                if self.restore_machine_helper:
                    jar_position = pos if pos is not None else recovery_pos
                    self.restore_machine_helper.store_jar_data(jar, jar_position)
                    if (
                            jar_position == "OUT"
                            or (jar_position == "_" and jar.status == "DONE")):
                        self.restore_machine_helper.remove_jar_data(jar.barcode)

            except Exception as e:  # pylint: disable=broad-except
                self.handle_exception(e)

            self.main_window.home_page.update_jar_pixmaps()
            self.ws_server.refresh_can_list()

    def get_machine_head_by_letter(self, letter):

        ret = None
        for m in self.machine_head_dict.values():
            if m and m.name[0] == letter:
                ret = m
                break
        return ret

    def create_purge_all_order(self, ):

        properties = {
            'meta': {
                "extra_info": 'PURGE ALL',
                'file name': tr_("PURGE_ALL"),
            },
            "extra_lines_to_print": [tr_("PURGE ALL"), ],
            "ingredients": [],
        }
        description = "PURGE ALL"
        self._do_create_order(properties, description, n_of_jars=0)
        self.main_window.order_page.populate_order_table()

    def _build_ingredient_volume_map_helper(  # pylint: disable=too-many-arguments
            self, ingredient_volume_map,
            visited_head_names, pigment_name,
            requested_quantity_gr, remaining_volume,
            dispense_not_successful
    ):

        for m in self.machine_head_dict.values():
            # if m and m.name not in visited_head_names:
            if m and (dispense_not_successful or m.name not in visited_head_names):
                specific_weight = m.get_specific_weight(pigment_name)
                if specific_weight > 0:
                    ingredient_volume_map[pigment_name][m.name] = 0
                    available_gr = m.get_available_weight(pigment_name)
                    if available_gr > EPSILON:
                        if available_gr >= requested_quantity_gr:
                            _quantity_gr = requested_quantity_gr
                        else:
                            _quantity_gr = available_gr
                        vol = _quantity_gr / specific_weight
                        vol = round(vol, 4)
                        ingredient_volume_map[pigment_name][m.name] = vol
                        remaining_volume += vol
                        requested_quantity_gr -= _quantity_gr
                        if requested_quantity_gr < EPSILON:
                            break
        return requested_quantity_gr, remaining_volume

    def get_available_pigments(self):

        available_pigments = {}
        for m in self.machine_head_dict.values():
            if m:

                for pig in m.pigment_list:
                    available_pigments[pig["name"]] = pig

        return available_pigments

    @staticmethod
    def update_tintometer_data_on_all_heads():

        for m in QApplication.instance().machine_head_dict.values():
            if m:
                if not m.pigment_list:
                    t = m.update_tintometer_data()
                    asyncio.ensure_future(t)

    def retrive_formula_total_vol(self, start_ingredient_volume_map, insufficient_pigments_map):

        total_volume = 0

        for key in start_ingredient_volume_map:
            for position in start_ingredient_volume_map[key]:
                total_volume += start_ingredient_volume_map[key][position]

        for key, insuff_pigmnt_gr in insufficient_pigments_map.items():
            for m in self.machine_head_dict.values():
                if not m:
                    continue
                if key not in m.get_machine_pigments():
                    continue
                specific_weight = m.get_specific_weight(key)
                if specific_weight > 0:
                    insuff_pigmnt_vol = insuff_pigmnt_gr / specific_weight
                    total_volume += insuff_pigmnt_vol

        logging.warning(f'formula total_volume: {total_volume}')
        return total_volume

    def build_insufficient_pigments_infos(self, insufficient_pigments):
        insuff_pigmts = list(insufficient_pigments.keys())
        info_insuff_pigmts = []

        for m in filter(None, self.machine_head_dict.values()):
            # m.get_pigment_list() = [('pigment', 'C01'), ...]
            m_pig_list = m.get_pigment_list()
            for ll_pigmnt, _ in m_pig_list:
                if ll_pigmnt in insuff_pigmts:
                    info_insuff_pigmts.append((ll_pigmnt, m.name))

        logging.debug('>>>> info_insuff_pigmts: %s', info_insuff_pigmts)
        return info_insuff_pigmts

    def get_restorable_jars_for_recovery_mode(self):
        if not self.restore_machine_helper:
            return []
        
        restorable_jars_dict = self.restore_machine_helper.read_data()
        lista = []
        for key, val in restorable_jars_dict.items():
            j_status = not (
                val.get('jar_status') == "ERROR"
                or val.get('dispensation') in ("ongoing", "dispensation_failure")
            )
            restorable_jar = (key, val['pos'], j_status)
            lista.append(restorable_jar)
        return lista

    def recovery_mode_delete_jar_task(self, jar_code, jar_pos):
        if not self.restore_machine_helper:
            raise RuntimeError("Missing restore_machine_helper ... Aborting")
        self.restore_machine_helper.recovery_task_deletion(jar_code)
        logging.warning(f"jar_pos -> {jar_pos}")
        logging.warning(f"jar_code -> {jar_code}")
        if jar_pos.strip() not in ('IN', 'IN_A'):

            order_nr, index = decompile_barcode(jar_code)
            try:
                order = self.db_session.query(Order).filter(Order.order_nr == order_nr).one()
            except NoResultFound:
                logging.error(f"ERROR: Barcode {jar_code} not found in db!")
                return
            query_ = self.db_session.query(Jar).filter(Jar.order == order).filter(Jar.index == index)
            jar = query_.first()
            logging.warning(f"founded jar: {jar}")
            if jar:
                jar.status = 'ERROR'
                self.db_session.commit()

    async def _handle_crx_barcode_input(self):
        A = self.get_machine_head_by_letter("A")

        shuttle_event = asyncio.Event()
        formula_event = asyncio.Event()

        shuttle_barcode = ""
        formula_barcode = ""

        async def validate_shuttle(barcode: str):
            logging.warning(f"barcode: {barcode}")
            shuttle_label = normalize_shuttle_barcode_label_text(barcode)
            if shuttle_label is None:
                return False, "INVALID SHUTTLE BARCODE: {}", barcode
            try:
                ret = await A.call_api_rest("apiV1/package", "GET", {}, 1.5)
                if not ret or ret.get("objects") is None:
                    return False, "Impossibile to retrieve packages data", ""
                if not ret.get("objects"):
                    return False, "HEAD 1 (A): no package data found", ""

                packages = ret["objects"]
                size_map, duplicate_labels = build_shuttle_barcode_size_map(
                    packages)

                if shuttle_label in size_map:
                    self.shuttle_size_from_barcode_scanner = (
                        size_map[shuttle_label])
                    logging.warning(
                        f"SHUTTLE - {shuttle_label}: "
                        f"{size_map[shuttle_label]}")
                    return True, "", ""
                if shuttle_label in duplicate_labels:
                    return (
                        False,
                        "AMBIGUOUS SHUTTLE BARCODE: {}",
                        shuttle_label,
                    )
                return False, "UNKNOWN SHUTTLE: {}", shuttle_label

            except Exception as e:
                logging.error(f"An unexpected error has been occurred: {e}")
                return False, "An unexpected error has been occurred.", ""

        def on_shuttle_ok():
            nonlocal shuttle_barcode
            shuttle_barcode = self.main_window.input_dialog.get_content_text().strip()
            shuttle_event.set()
            logging.warning(f"Shuttle barcode received: {shuttle_barcode}")

        def on_formula_ok():
            nonlocal formula_barcode
            raw = self.main_window.input_dialog.get_content_text()
            formula_barcode = "".join(raw.split())
            formula_barcode = formula_barcode[:12]
            formula_event.set()
            logging.warning(f"Formula barcode received: {formula_barcode}")

        while True:
            shuttle_event.clear()
            self.main_window.open_input_dialog(
                message=tr_("Scan shuttle barcode"),
                content="",
                ok_cb=on_shuttle_ok,
                ok_on_enter=True
            )
            await shuttle_event.wait()

            valid, msg, args = await validate_shuttle(shuttle_barcode)
            if valid:
                self.main_window.hide_input_dialog()
                break

            logging.warning(f"Invalid shuttle barcode: {shuttle_barcode} - {msg}")
            self.main_window.hide_input_dialog()
            self.main_window.open_alert_dialog(args, fmt=msg, title="ERROR BARCODE SHUTTLE")

        while True:
            formula_event.clear()
            self.main_window.open_input_dialog(
                message=tr_("Scan order barcode"),
                content="",
                ok_cb=on_formula_ok,
                ok_on_enter=True
            )
            await formula_event.wait()

            if BarCodeReader.is_valid_alfa_barcode(formula_barcode):
                self.main_window.hide_input_dialog()
                break

            logging.warning(f"Invalid formula barcode: {formula_barcode}")
            self.main_window.hide_input_dialog()
            self.main_window.open_alert_dialog(
                (formula_barcode,),
                fmt="Invalid order barcode: {}",
                title="ERROR ORDER BARCODE"
            )

        logging.warning(f"Barcodes collected — Shuttle: {shuttle_barcode}, Formula: {formula_barcode}")
        
        self.ready_to_read_a_barcode = True
        
        result = await self.on_barcode_read(formula_barcode)
        if not result:
            logging.warning("on_barcode_read failed, resetting ready_to_read_a_barcode state")
            self.ready_to_read_a_barcode = True
