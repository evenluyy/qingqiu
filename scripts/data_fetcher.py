import logging
import os
import re
import shutil
import json
import time

import random
import base64
from datetime import datetime
from selenium import webdriver
from selenium.webdriver.edge.service import Service as EdgeService
from webdriver_manager.microsoft import EdgeChromiumDriverManager
from selenium.webdriver.chrome.service import Service as ChromeService
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.wait import WebDriverWait
from error_watcher import ErrorWatcher
from typing import Optional

from const import *

from captcha_solver.tencent import TencentCaptchaHandler
from fetchers import vue_state
import browser_session
import platform


def _mask_account(value: str) -> str:
    """脱敏账号（邮箱/手机号）：保留首尾少量字符。"""
    if not value:
        return ""
    value = str(value)
    if "@" in value:
        local, _, domain = value.partition("@")
        if len(local) <= 2:
            masked_local = local[:1] + "*"
        else:
            masked_local = local[:1] + "*" * (len(local) - 2) + local[-1]
        return f"{masked_local}@{domain}"
    if len(value) <= 4:
        return "*" * len(value)
    return value[:2] + "*" * (len(value) - 4) + value[-2:]


def _mask_user_id(value: str) -> str:
    """脱敏户号：仅保留末 4 位。"""
    if not value:
        return ""
    value = str(value)
    if len(value) <= 4:
        return "*" * len(value)
    return "*" * (len(value) - 4) + value[-4:]


def _mask_name(value: str) -> str:
    """脱敏姓名/户名：保留首字，其余用 * 代替。"""
    if not value:
        return ""
    value = str(value)
    if len(value) <= 1:
        return "*"
    return value[0] + "*" * (len(value) - 1)


def _mask_user_ids(values) -> str:
    """批量脱敏户号列表，用于日志展示。"""
    return "[" + ", ".join(_mask_user_id(v) for v in (values or [])) + "]"


class DataFetcher:

    def __init__(self, username: str, password: str):
        if 'PYTHON_IN_DOCKER' not in os.environ:
            from const import load_project_env
            load_project_env()
        self._username = username
        self._password = password

        self.tencent_captcha = TencentCaptchaHandler()
        self._captcha_solver = os.getenv("CAPTCHA_SOLVER", "local").lower()
        if self._captcha_solver not in ("local", "llm"):
            logging.warning("CAPTCHA_SOLVER 无效值 '%s'，回退为 local", self._captcha_solver)
            self._captcha_solver = "local"
        logging.info("验证码识别模式: %s", "LLM 大模型" if self._captcha_solver == "llm" else "本地 OCR/图像匹配")

        self.DRIVER_IMPLICITY_WAIT_TIME = int(os.getenv("DRIVER_IMPLICITY_WAIT_TIME", 60))
        self.RETRY_TIMES_LIMIT = int(os.getenv("RETRY_TIMES_LIMIT", 5))
        self.LOGIN_EXPECTED_TIME = int(os.getenv("LOGIN_EXPECTED_TIME", 10))
        self.RETRY_WAIT_TIME_OFFSET_UNIT = int(os.getenv("RETRY_WAIT_TIME_OFFSET_UNIT", 10))
        self.IGNORE_USER_ID = [uid.strip() for uid in os.getenv("IGNORE_USER_ID", "xxxxx,xxxxx").split(",") if uid.strip()]
        self.QR_CODE_LOGIN_WAIT_COUNT = int(os.getenv("QR_CODE_LOGIN_WAIT_COUNT", 7))
        self.QR_CODE_LOGIN_WAIT_TIME_INTERVAL_UNIT = int(os.getenv("QR_CODE_LOGIN_WAIT_TIME_INTERVAL_UNIT", 10))
        # 用户名映射: 优先使用 USER_NAMES 手动配置，未配置的户号再由 _get_user_ids 从网站自动填充
        self._user_name_map = self._parse_user_names(os.getenv("USER_NAMES", ""))
        # 记录来自 USER_NAMES 的户号，热重载时用于区分「删配置」与「网站自动填充」
        self._user_names_from_config = set(self._user_name_map.keys())
        if self._user_name_map:
            logging.info("已从 USER_NAMES 加载 %d 个户号名称", len(self._user_name_map))
        # 户号 -> 网站下拉框选项原文，切换户号时按原文匹配（USER_NAMES 的自定义名称不会出现在下拉框里）
        self._option_label_map = {}
        # 网站返回的全部户号顺序（含忽略户）。下拉索引按这个，不按过滤后的处理序号
        self._user_id_order: list[str] = []
        # 本地运行用更短的步骤等待
        self._step_wait = 2 if 'PYTHON_IN_DOCKER' not in os.environ else self.RETRY_WAIT_TIME_OFFSET_UNIT
        logging.info(f"数据抓取器初始化完成: 用户={_mask_account(username)}, 步骤等待={self._step_wait}s, "
                     f"隐式等待={self.DRIVER_IMPLICITY_WAIT_TIME}s, 重试次数={self.RETRY_TIMES_LIMIT}")

    def reload_from_env(self) -> None:
        """Web 控制台修改 .env 后热更新运行时配置。"""
        self._username = os.getenv("PHONE_NUMBER", self._username)
        self._password = os.getenv("PASSWORD", self._password)
        solver = os.getenv("CAPTCHA_SOLVER", self._captcha_solver).lower()
        if solver in ("local", "llm"):
            self._captcha_solver = solver
        self.DRIVER_IMPLICITY_WAIT_TIME = int(os.getenv("DRIVER_IMPLICITY_WAIT_TIME", self.DRIVER_IMPLICITY_WAIT_TIME))
        self.RETRY_TIMES_LIMIT = int(os.getenv("RETRY_TIMES_LIMIT", self.RETRY_TIMES_LIMIT))
        self.RETRY_WAIT_TIME_OFFSET_UNIT = int(
            os.getenv("RETRY_WAIT_TIME_OFFSET_UNIT", self.RETRY_WAIT_TIME_OFFSET_UNIT)
        )
        self.IGNORE_USER_ID = [
            uid.strip() for uid in os.getenv("IGNORE_USER_ID", "").split(",") if uid.strip()
        ]
        # USER_NAMES 变更：新配置覆盖；从配置中移除的户号清掉自定义名，下次抓取再从网站补
        new_user_names = self._parse_user_names(os.getenv("USER_NAMES", ""))
        for uid in self._user_names_from_config - set(new_user_names):
            self._user_name_map.pop(uid, None)
        self._user_name_map.update(new_user_names)
        self._user_names_from_config = set(new_user_names.keys())
        self.QR_CODE_LOGIN_WAIT_COUNT = int(
            os.getenv("QR_CODE_LOGIN_WAIT_COUNT", self.QR_CODE_LOGIN_WAIT_COUNT)
        )
        self.QR_CODE_LOGIN_WAIT_TIME_INTERVAL_UNIT = int(
            os.getenv("QR_CODE_LOGIN_WAIT_TIME_INTERVAL_UNIT", self.QR_CODE_LOGIN_WAIT_TIME_INTERVAL_UNIT)
        )
        self._step_wait = 2 if "PYTHON_IN_DOCKER" not in os.environ else self.RETRY_WAIT_TIME_OFFSET_UNIT
        logging.info(
            "DataFetcher 配置已热重载: 用户=%s, CAPTCHA_SOLVER=%s, USER_NAMES 数量=%s",
            _mask_account(self._username),
            self._captcha_solver,
            len(self._user_names_from_config),
        )

    def _click_button(self, driver, button_search_type, button_search_key):
        '''wrapped click function, click only when the element is clickable'''
        click_element = driver.find_element(button_search_type, button_search_key)
        WebDriverWait(driver, self.DRIVER_IMPLICITY_WAIT_TIME).until(EC.element_to_be_clickable(click_element))
        driver.execute_script("arguments[0].click();", click_element)

    def _wait_for_post_login_state(self, driver, timeout=12) -> str:
        """Wait after password submit and return the detected state."""
        try:
            WebDriverWait(driver, timeout).until(
                lambda d: d.current_url != LOGIN_URL
                or self.tencent_captcha.has_captcha(d)
                or bool(self._get_error_message(d, "//div[@class='errmsg-tip']//span"))
            )
        except Exception:
            pass

        if driver.current_url != LOGIN_URL:
            return "success"
        if self.tencent_captcha.has_captcha(driver):
            return "captcha"
        if self._get_error_message(d, "//div[@class='errmsg-tip']//span"):
            return "error"
        return "unknown"

    # Stealth JS: 完整覆盖自动化检测特征
    _STEALTH_JS = """
    // navigator.webdriver
    Object.defineProperty(navigator, 'webdriver', {get: () => undefined});

    # languages & platform（运行时由 _get_stealth_js 注入）
    Object.defineProperty(navigator, 'languages', {get: () => __NAV_LANGUAGES__});
    Object.defineProperty(navigator, 'platform', {get: () => '__NAV_PLATFORM__'});

    // plugins (模拟有真实插件)
    Object.defineProperty(navigator, 'plugins', {
        get: () => {
            const arr = [
                {name:'Chrome PDF Plugin',filename:'internal-pdf-viewer',description:'Portable Document Format',
                 length:1,0:{type:'application/x-google-chrome-pdf',suffixes:'pdf'}},
                {name:'Chrome PDF Viewer',filename:'mhjfbmdgcfjbbpaeojofohoefgiehjai',description:'',
                 length:1,0:{type:'application/pdf',suffixes:'pdf'}},
                {name:'Native Client',filename:'internal-nacl-plugin',description:'',
                 length:2,0:{type:'application/x-nacl',suffixes:''},1:{type:'application/x-pnacl',suffixes:''}}
            ];
            arr.item = i => arr[i];
            arr.namedItem = n => arr.find(p => p.name === n);
            arr.refresh = () => {};
            return arr;
        }
    });

    // mimeTypes
    Object.defineProperty(navigator, 'mimeTypes', {
        get: () => {
            const arr = [
                {type:'application/pdf',suffixes:'pdf',description:'Portable Document Format',
                 enabledPlugin:{name:'Chrome PDF Plugin'}},
                {type:'application/x-google-chrome-pdf',suffixes:'pdf',description:'Portable Document Format',
                 enabledPlugin:{name:'Chrome PDF Plugin'}}
            ];
            arr.item = i => arr[i];
            arr.namedItem = n => arr.find(m => m.type === n);
            return arr;
        }
    });

    // chrome runtime (模拟真实 Chrome 对象)
    if (!window.chrome) window.chrome = {};
    if (!window.chrome.runtime) {
        window.chrome.runtime = {
            connect: function(){return {onMessage:{addListener:function(){}},postMessage:function(){},disconnect:function(){}}},
            sendMessage: function(){},
            onMessage: {addListener:function(){}},
            id: undefined
        };
    }
    window.chrome.csi = function(){};
    window.chrome.loadTimes = function(){return {commitLoadTime:Date.now()/1000,requestTime:Date.now()/1000}};

    // 修复 iframe contentWindow 检测
    const originalContentWindow = Object.getOwnPropertyDescriptor(HTMLIFrameElement.prototype,'contentWindow');
    Object.defineProperty(HTMLIFrameElement.prototype,'contentWindow',{
        get: function(){
            const result = originalContentWindow.get.call(this);
            if (result) {
                try {
                    Object.defineProperty(result.navigator,'webdriver',{get:()=>undefined});
                } catch(e){}
            }
            return result;
        }
    });

    // permissions query (Notification.permission 检测)
    const originalQuery = window.navigator.permissions.query;
    window.navigator.permissions.query = function(params){
        if (params.name === 'notifications') {
            return Promise.resolve({state: Notification.permission});
        }
        return originalQuery.call(this, params);
    };

    // WebGL vendor & renderer (避免暴露 SwiftShader)
    const getParameter = WebGLRenderingContext.prototype.getParameter;
    WebGLRenderingContext.prototype.getParameter = function(param){
        if (param === 37445) return 'Google Inc. (Intel)';
        if (param === 37446) return 'ANGLE (Intel, Intel(R) UHD Graphics 630, OpenGL 4.5)';
        return getParameter.call(this, param);
    };
    """

    @staticmethod
    def _get_stealth_js() -> str:
        """按运行环境生成 CDP 反检测脚本，避免 Linux Docker 伪装成 Win32。"""
        if platform.system() == "Windows":
            nav_platform = "Win32"
            languages = ["zh-CN", "zh", "en-US", "en"]
        else:
            nav_platform = os.getenv("BROWSER_NAV_PLATFORM", "Linux x86_64")
            lang_env = os.getenv("BROWSER_LANGUAGE", "zh-CN,zh,en-US,en")
            languages = [part.strip() for part in lang_env.split(",") if part.strip()]
        langs_json = json.dumps(languages, ensure_ascii=False)
        return DataFetcher._STEALTH_JS.replace("__NAV_LANGUAGES__", langs_json).replace(
            "__NAV_PLATFORM__", nav_platform
        )

    @staticmethod
    def _inject_stealth_cdp(driver) -> None:
        # selenium 4.34 + Chromium 148 的 CDP 协议变更可能导致后续
        # execute_script() 报 Runtime.evaluate 错误。Docker/Linux 环境下
        # Chrome options 已有足够反检测能力，默认跳过 CDP 注入。
        enable_cdp = os.getenv("ENABLE_CDP_STEALTH", "").lower() in ("true", "1", "yes")
        if not enable_cdp:
            logging.info("CDP stealth injection skipped (set ENABLE_CDP_STEALTH=true to enable)")
            return
        try:
            driver.execute_cdp_cmd(
                "Page.addScriptToEvaluateOnNewDocument",
                {"source": DataFetcher._get_stealth_js()},
            )
            logging.info("已注入反 webdriver 检测脚本 (CDP)")
        except Exception as exc:
            logging.warning("CDP 注入失败 (非致命): %s", exc)

    @staticmethod
    def _human_delay(min_s=0.3, max_s=1.2):
        """生成随机人类行为延迟"""
        time.sleep(random.uniform(min_s, max_s))

    @staticmethod
    def _human_type(element, text, min_delay=0.05, max_delay=0.15):
        """模拟人类逐字输入"""
        for char in text:
            element.send_keys(char)
            time.sleep(random.uniform(min_delay, max_delay))

    @staticmethod
    def _find_chromedriver() -> ChromeService:
        """Linux 桌面环境查找 chromedriver（含 CloakBrowser 缓存）。"""
        path = shutil.which("chromedriver") or shutil.which("chromedriver.exe")
        if path:
            return ChromeService(executable_path=path)

        for base in [
            os.path.expanduser("~/.cloakbrowser"),
            os.path.join(os.environ.get("LOCALAPPDATA", ""), ".cloakbrowser"),
        ]:
            if not base or not os.path.isdir(base):
                continue
            try:
                for root, dirs, files in os.walk(base):
                    fname = "chromedriver.exe" if "chromedriver.exe" in files else (
                        "chromedriver" if "chromedriver" in files else None
                    )
                    if fname:
                        candidate = os.path.join(root, fname)
                        if os.path.isfile(candidate):
                            return ChromeService(executable_path=candidate)
                    if root.count(os.sep) - base.count(os.sep) > 2:
                        dirs.clear()
            except Exception:
                pass

        try:
            return ChromeService()
        except Exception:
            pass
        raise RuntimeError("ChromeDriver 未找到，请安装 chromedriver 或 chromium-driver")

    @staticmethod
    def _build_chrome_options(in_docker: bool) -> tuple:
        """构建 Chrome 反检测参数（对齐 upstream 精华 + 保留 CDP 伪装）。"""
        browser_window_size = os.getenv("BROWSER_WINDOW_SIZE", "1158,848")
        browser_language = os.getenv("BROWSER_LANGUAGE", "zh-HK,zh,en-US,en,zh-CN")
        browser_ua = os.getenv("BROWSER_USER_AGENT", "").strip()
        browser_device_scale_factor = os.getenv("BROWSER_DEVICE_SCALE_FACTOR", "2")
        browser_language_primary = browser_language.split(",")[0].strip()

        if in_docker and not browser_ua:
            browser_ua = (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
            )

        chrome_options = webdriver.ChromeOptions()
        chrome_options.add_argument("--no-sandbox")
        chrome_options.add_argument("--disable-gpu")
        chrome_options.add_argument("--disable-dev-shm-usage")
        chrome_options.add_argument("--start-maximized")
        chrome_options.add_argument(f"--window-size={browser_window_size}")
        chrome_options.add_argument(f"--lang={browser_language_primary}")
        chrome_options.add_argument("--disable-blink-features=AutomationControlled")
        chrome_options.add_experimental_option("excludeSwitches", ["enable-automation"])
        chrome_options.add_experimental_option("useAutomationExtension", False)
        # 持久 profile：养瑞数/TDID/TDC_itoken，跨轮复用身份
        profile = browser_session.profile_dir()
        chrome_options.add_argument(f"--user-data-dir={profile}")
        chrome_options.page_load_strategy = "eager"
        if browser_ua:
            chrome_options.add_argument(f"user-agent={browser_ua}")
        chrome_options.add_argument(f"--force-device-scale-factor={browser_device_scale_factor}")
        chrome_options.add_argument("--high-dpi-support=1")
        chrome_options.add_experimental_option(
            "prefs",
            {
                "intl.accept_languages": browser_language,
                "credentials_enable_service": False,
                "profile.password_manager_enabled": False,
            },
        )
        return chrome_options, browser_language_primary, browser_window_size, browser_device_scale_factor

    def _get_webdriver(self):
        logging.info(f"正在初始化 WebDriver, 平台: {platform.system()}")
        profile = browser_session.profile_dir()
        logging.info("浏览器 profile: %s", profile)
        if platform.system() == 'Windows':
            from selenium.webdriver.edge.options import Options as EdgeOptions
            edge_options = EdgeOptions()
            edge_options.add_argument("--start-maximized")
            edge_options.add_argument("--disable-blink-features=AutomationControlled")
            edge_options.add_experimental_option("excludeSwitches", ["enable-automation"])
            edge_options.add_experimental_option("useAutomationExtension", False)
            edge_options.add_argument(f"--user-data-dir={profile}")
            edge_options.page_load_strategy = "eager"
            edge_options.add_argument(
                "user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36 Edg/136.0.0.0")
            logging.info("使用 Edge 浏览器 (Windows 模式)")
            driver = webdriver.Edge(
                service=EdgeService(EdgeChromiumDriverManager(
                    url="https://msedgedriver.microsoft.com/",
                    latest_release_url="https://msedgedriver.microsoft.com/LATEST_RELEASE"
                ).install()),
                options=edge_options
            )
            driver.implicitly_wait(self.DRIVER_IMPLICITY_WAIT_TIME)
            self._inject_stealth_cdp(driver)
            driver.maximize_window()
        else:
            in_docker = "PYTHON_IN_DOCKER" in os.environ
            chrome_options, _, window_size, device_scale = self._build_chrome_options(in_docker)
            if in_docker:
                chrome_options.add_argument("--headless=new")
                chrome_options.binary_location = "/usr/bin/chromium"
                service = ChromeService(executable_path="/usr/bin/chromedriver")
                logging.info("使用 Chromium 浏览器 (Docker headless 模式)")
            else:
                service = self._find_chromedriver()
                logging.info("使用 Chrome 浏览器 (桌面模式)")

            driver = webdriver.Chrome(options=chrome_options, service=service)
            driver.implicitly_wait(self.DRIVER_IMPLICITY_WAIT_TIME)
            self._inject_stealth_cdp(driver)
            if in_docker:
                width, height = map(int, window_size.split(","))
                driver.set_window_size(width, height)
                try:
                    driver.execute_cdp_cmd(
                        "Emulation.setDeviceMetricsOverride",
                        {
                            "width": width,
                            "height": height,
                            "deviceScaleFactor": int(device_scale),
                            "mobile": False,
                            "dontSetVisibleSize": False,
                        },
                    )
                except Exception as exc:
                    logging.warning("CDP 设置 viewport 失败: %s", exc)
            else:
                driver.maximize_window()

        logging.info("WebDriver 初始化完成")
        return driver

    def _release_driver(self, driver) -> None:
        """结束或失败时释放浏览器；避免 chromium 占资源拖到下次定时任务。"""
        if driver is None:
            return
        try:
            ErrorWatcher.instance().set_driver(None)
        except Exception:
            pass
        service = getattr(driver, "service", None)
        try:
            driver.quit()
            logging.info("浏览器已关闭")
        except Exception as exc:
            logging.warning("driver.quit 失败: %s", exc)
        # quit 偶发留 chromedriver 子进程
        try:
            proc = getattr(service, "process", None) if service else None
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        except Exception:
            pass

    def _try_reuse_session(self, driver) -> list:
        """尝试恢复会话并验证能拉到户号；成功返回户号列表，失败返回空列表。"""
        if not browser_session.session_reuse_enabled():
            logging.info("SESSION_REUSE 已关闭，跳过会话复用")
            return []
        age = browser_session.session_age_seconds()
        max_age = browser_session.SESSION_REUSE_MAX_AGE_SECONDS
        if age is None or age > max_age:
            if age is None:
                logging.info("会话时间未知或无文件，跳过复用，直接登录")
            else:
                logging.info(
                    "会话已超过 %.0f 分钟（上限 60 分钟），跳过复用，直接登录",
                    age / 60.0,
                )
            return []
        logging.info(
            "尝试复用已保存会话（免登录，已保存 %.0f 分钟，上限 60 分钟）...",
            age / 60.0,
        )
        restored = browser_session.restore_session(driver)
        try:
            driver.get(BALANCE_URL)
            WebDriverWait(driver, min(20, self.DRIVER_IMPLICITY_WAIT_TIME)).until(
                EC.presence_of_element_located((By.TAG_NAME, "body"))
            )
            time.sleep(min(3, self._step_wait))
        except Exception as exc:
            logging.info("会话探测打开余额页失败: %s", exc)
            return []
        if not browser_session.is_logged_in_page(driver):
            logging.info("会话复用失败：仍在登录页或未见用户区")
            return []
        house_timeout = max(20, self._step_wait * 2) if restored else min(8, self._step_wait)
        if not self._wait_house_selector(driver, timeout=house_timeout):
            logging.info(
                "会话复用失败：未见户号控件（restored=%s, wait=%ss），改走登录",
                restored,
                house_timeout,
            )
            return []
        try:
            user_ids = self._get_user_ids(driver, wait_house=False) or []
        except Exception as exc:
            logging.info("会话复用失败：拉取户号异常: %s", exc)
            return []
        if not user_ids:
            logging.info("会话复用失败：户号列表为空（按无可用会话处理）")
            return []
        logging.info("会话复用成功，共 %d 个户号: %s", len(user_ids), _mask_user_ids(user_ids))
        return user_ids

    def _perform_login(self, driver) -> None:
        """执行登录：本地强制扫码；Docker 走 LOGIN_METHOD / DEBUG_MODE。"""
        in_docker = "PYTHON_IN_DOCKER" in os.environ
        if not in_docker:
            logging.info("本地运行：会话不可用，使用扫码登录")
            driver.get(LOGIN_URL)
            WebDriverWait(driver, self.DRIVER_IMPLICITY_WAIT_TIME * 3).until(
                EC.visibility_of_element_located((By.CLASS_NAME, "user"))
            )
            time.sleep(self._step_wait)
            if not self._qr_login(driver, reason="本地扫码登录"):
                raise Exception("扫码登录失败")
            return

        login_method = os.getenv("LOGIN_METHOD", "password").lower()
        if login_method == "qrcode":
            logging.info("登录方式: 扫码登录")
            driver.get(LOGIN_URL)
            WebDriverWait(driver, self.DRIVER_IMPLICITY_WAIT_TIME * 3).until(
                EC.visibility_of_element_located((By.CLASS_NAME, "user"))
            )
            time.sleep(self._step_wait)
            if self._qr_login(driver, reason="直接扫码登录"):
                logging.info("扫码登录成功!")
            else:
                raise Exception("扫码登录失败")
        elif os.getenv("DEBUG_MODE", "false").lower() == "true":
            if self._login(driver, phone_code=True):
                logging.info("登录成功")
            else:
                logging.info("登录失败")
                raise Exception("登录失败")
        else:
            if self._login(driver):
                logging.info("登录成功")
            else:
                logging.info("登录失败")
                raise Exception("登录失败")

    def _solve_captcha_local(self, driver) -> bool:
        """本地 OCR/图像匹配解算点选验证码。"""
        self.tencent_captcha.wait_for_captcha(driver, timeout=15)
        captcha_info = self.tencent_captcha.get_info(driver)
        _mode_label = {"point_click": "点选", "slider": "滑块", "unknown": "未知"}
        logging.info(
            "本地验证码检测: 类型=%s, 提示=%s",
            _mode_label.get(captcha_info.get("mode"), captcha_info.get("mode")),
            captcha_info.get("prompt", ""),
        )

        if captcha_info.get("mode") not in ("point_click", "unknown"):
            logging.error("当前验证码非点选类型: %s", captcha_info.get("mode"))
            return False

        for retry_times in range(1, self.RETRY_TIMES_LIMIT + 1):
            logging.info("开始第 %s 次本地点选验证码识别...", retry_times)
            if self.tencent_captcha.solve_point_click_captcha(driver, self.DRIVER_IMPLICITY_WAIT_TIME):
                if driver.current_url != LOGIN_URL or not self.tencent_captcha.has_captcha(driver):
                    return True
            logging.info("第 %s 次本地点选验证码识别失败, 正在刷新...", retry_times)
            self.tencent_captcha.refresh_captcha(driver)
            self._human_delay(1.0, 2.5)
        return False

    def _solve_captcha(self, driver) -> bool:
        """根据 CAPTCHA_SOLVER 环境变量选择 LLM 或本地识别。"""
        if self._captcha_solver == "llm":
            from captcha_solver.llm_solver import llm_api_key

            if not llm_api_key():
                logging.error("CAPTCHA_SOLVER=llm 但未配置 LLM_API_KEY")
                return False
            logging.info("使用 LLM 大模型识别验证码")
            from captcha_solver.browser_llm import solve_captcha_in_browser
            try:
                return solve_captcha_in_browser(
                    driver,
                    max_retries=self.RETRY_TIMES_LIMIT,
                    timeout=min(15, self.DRIVER_IMPLICITY_WAIT_TIME),
                )
            except Exception as exc:
                logging.error("LLM 验证码识别失败: %s", exc)
                return False
        return self._solve_captcha_local(driver)

    @ErrorWatcher.watch
    def _login(self, driver, phone_code = False):
        logging.info(f"开始登录流程, 账号: {_mask_account(self._username)}, 手机验证码模式: {'是' if phone_code else '否'}")
        try:
            driver.get(LOGIN_URL)
            WebDriverWait(driver, self.DRIVER_IMPLICITY_WAIT_TIME * 3).until(EC.visibility_of_element_located((By.CLASS_NAME, "user")))
        except:
            logging.debug(f"打开登录页面失败: {LOGIN_URL}")
        logging.info(f"已打开登录页面: {LOGIN_URL}")
        time.sleep(self._step_wait * 2)
        # swtich to username-password login page
        # 临时关闭隐式等待，避免与 WebDriverWait 叠加导致超时
        driver.implicitly_wait(0)
        try:
            WebDriverWait(driver, 10).until(
                EC.invisibility_of_element_located((By.CLASS_NAME, 'el-loading-mask')))
        finally:
            driver.implicitly_wait(self.DRIVER_IMPLICITY_WAIT_TIME)  # 恢复隐式等待

        element = WebDriverWait(driver, self.DRIVER_IMPLICITY_WAIT_TIME).until(
            EC.presence_of_element_located((By.CLASS_NAME, 'user')))
        driver.execute_script("arguments[0].click();", element)
        logging.info("点击「账号密码登录」切换")
        self._click_button(driver, By.XPATH, '//*[@id="login_box"]/div[1]/div[1]/div[2]/span')
        time.sleep(self._step_wait)
        # click agree button
        self._click_button(driver, By.XPATH, '//*[@id="login_box"]/div[2]/div[1]/form/div[1]/div[3]/div/span[2]')
        logging.info("已勾选「同意」协议")
        time.sleep(self._step_wait)
        if phone_code:
            self._click_button(driver, By.XPATH, '//*[@id="login_box"]/div[1]/div[1]/div[3]/span')
            input_elements = driver.find_elements(By.CLASS_NAME, "el-input__inner")
            input_elements[2].send_keys(self._username)
            logging.info(f"已输入手机号: {_mask_account(self._username)}")
            self._click_button(driver, By.XPATH, '//*[@id="login_box"]/div[2]/div[2]/form/div[1]/div[2]/div[2]/div/a')
            code = input("Input your phone verification code: ")
            input_elements[3].send_keys(code)
            logging.info(f"已输入手机验证码: {'*' * len(code)}")
            # click login button
            self._click_button(driver, By.XPATH, '//*[@id="login_box"]/div[2]/div[2]/form/div[2]/div/button/span')
            time.sleep(self._step_wait * 2)
            logging.info("已点击登录按钮")

            return True
        # 增加判空校验便于测试fallback
        elif self._password is not None and len(self._password) > 0:
            # input username and password (模拟人类逐字输入)
            input_elements = driver.find_elements(By.CLASS_NAME, "el-input__inner")
            self._human_delay(0.5, 1.0)
            self._human_type(input_elements[0], self._username)
            self._human_delay(0.3, 0.8)
            self._human_type(input_elements[1], self._password)
            logging.info(f"已输入账号密码, 账号: {_mask_account(self._username)}")

            rk001_backoff = 60  # RK001 首次退避等待秒数
            for login_attempt in range(1, self.RETRY_TIMES_LIMIT + 1):
                # click login button
                self._human_delay(0.5, 1.5)
                self._click_button(driver, By.CLASS_NAME, "el-button.el-button--primary")
                time.sleep(self._step_wait * 2)
                logging.info(f"已点击登录按钮 (第 {login_attempt}/{self.RETRY_TIMES_LIMIT} 次)")

                # Wait for post-login state: success, captcha, or error
                post_login_state = self._wait_for_post_login_state(driver)
                _state_label = {"success": "成功", "captcha": "验证码", "error": "错误", "timeout": "超时"}
                logging.info(f"登录后页面状态: {_state_label.get(post_login_state, post_login_state)}")

                if post_login_state == "success":
                    logging.info("密码登录成功!")
                    return True

                if post_login_state == "captcha":
                    if self._solve_captcha(driver):
                        time.sleep(self._step_wait)
                        if driver.current_url != LOGIN_URL:
                            logging.info("验证码识别成功, 已通过验证!")
                            return True
                    # 验证码流程报错时，验证可能其实已经通过、页面已跳转，先确认再决定是否转扫码
                    time.sleep(self._step_wait)
                    if "/login" not in (driver.current_url or ""):
                        logging.info(f"验证码流程未确认成功, 但页面已离开登录页 ({driver.current_url}), 视为登录成功")
                        return True
                    error = self._get_error_message(driver, "//div[@class='errmsg-tip']//span")
                    reason = (
                        f"验证码识别失败: {error}"
                        if error
                        else "验证码识别多次失败，已切换扫码登录"
                    )
                    logging.error("验证码识别多次失败, 尝试备选登录方案")
                    return self._fallback_login(driver, reason=reason)
                elif post_login_state == "error":
                    error = self._get_error_message(driver, "//div[@class='errmsg-tip']//span")
                    logging.info(f"登录错误信息: {error}")
                    # RK001 (网络连接超时) or similar transient errors: backoff and retry
                    if "RK001" in (error or "") or "超时" in (error or "") or "重试" in (error or ""):
                        logging.warning(f"检测到风控错误 [{error}], 退避等待 {rk001_backoff}s 后重试 ({login_attempt}/{self.RETRY_TIMES_LIMIT})...")
                        time.sleep(rk001_backoff)
                        rk001_backoff = min(rk001_backoff * 2, 300)  # 指数退避, 最大 5 分钟
                        # 刷新页面重新登录
                        try:
                            driver.get(LOGIN_URL)
                            WebDriverWait(driver, self.DRIVER_IMPLICITY_WAIT_TIME * 2).until(
                                EC.visibility_of_element_located((By.CLASS_NAME, "user")))
                            self._human_delay(1.0, 2.0)
                            # 重新切换到账号密码登录
                            element = WebDriverWait(driver, self.DRIVER_IMPLICITY_WAIT_TIME).until(
                                EC.presence_of_element_located((By.CLASS_NAME, 'user')))
                            driver.execute_script("arguments[0].click();", element)
                            self._click_button(driver, By.XPATH, '//*[@id="login_box"]/div[1]/div[1]/div[2]/span')
                            self._human_delay(0.5, 1.0)
                            self._click_button(driver, By.XPATH, '//*[@id="login_box"]/div[2]/div[1]/form/div[1]/div[3]/div/span[2]')
                            self._human_delay(0.5, 1.0)
                            input_elements = driver.find_elements(By.CLASS_NAME, "el-input__inner")
                            self._human_type(input_elements[0], self._username)
                            self._human_delay(0.3, 0.8)
                            self._human_type(input_elements[1], self._password)
                        except Exception:
                            pass
                        continue

            error = self._get_error_message(driver, "//div[@class='errmsg-tip']//span")
            reason = (
                f"密码登录失败: {error}" if error else "密码登录失败，已切换扫码登录"
            )
            return self._fallback_login(driver, reason=reason)

    def _get_error_message(self, driver, path) -> Optional[str]:
        """获取错误信息，如果不存在则返回 None"""
        # 关闭隐式等待
        driver.implicitly_wait(0)
        try:
            element = driver.find_element(By.XPATH, path)
            return element.text
        except Exception:
            return None
        finally:
            driver.implicitly_wait(self.DRIVER_IMPLICITY_WAIT_TIME)  # 恢复隐式等待

    def _fallback_login(self, driver, reason: str = "密码登录失败，已切换扫码登录") -> bool:
        """使用 fallback 登录"""
        fallback = os.getenv("LOGIN_FALLBACK", "").strip().lower()
        if fallback == "qrcode":
            logging.info("密码登录失败，切换为扫码登录 (LOGIN_FALLBACK=qrcode): %s", reason)
            return self._qr_login(driver, reason=reason)
        return False

    def _dismiss_login_overlays(self, driver) -> None:
        """关掉验证码弹层等遮挡，避免切不到二维码登录页。"""
        try:
            if getattr(self, "tencent_captcha", None) and self.tencent_captcha.has_captcha(driver):
                driver.execute_script(
                    """
                    document.querySelectorAll(
                      '#tCaptchaDyContent, .tencent-captcha-dy__warp, .tencent-captcha__wrapper, .tencent-captcha-dy__wrapper'
                    ).forEach(function(el){ try { el.remove(); } catch(e) {} });
                    """
                )
                logging.info("已移除残留验证码弹层，准备切换扫码登录")
        except Exception as exc:
            logging.debug("移除验证码弹层失败（可忽略）: %s", exc)
        for btn in driver.find_elements(By.CLASS_NAME, "button_confirm"):
            try:
                driver.execute_script("arguments[0].click();", btn)
            except Exception:
                pass

    def _prepare_qr_login_page(self, driver) -> None:
        """刷新登录页并点到二维码标签；用短显式等待，避免缺元素时被隐式等待拖很久。"""
        self._dismiss_login_overlays(driver)
        try:
            driver.get(LOGIN_URL)
            WebDriverWait(driver, min(20, self.DRIVER_IMPLICITY_WAIT_TIME)).until(
                EC.presence_of_element_located((By.TAG_NAME, "body"))
            )
            logging.info("已重新打开登录页以切换扫码")
        except Exception as exc:
            logging.warning("重新打开登录页失败，继续尝试当前页: %s", exc)

        time.sleep(self._step_wait)
        saved_wait = 0
        try:
            saved_wait = driver.timeouts.implicit_wait
        except Exception:
            pass
        driver.implicitly_wait(0)
        try:
            tab_selectors = [
                (By.CLASS_NAME, "qr_code"),
                (By.CSS_SELECTOR, ".qr_code"),
                (By.XPATH, "//*[contains(@class,'qr_code') or contains(text(),'扫码') or contains(text(),'二维码')]"),
            ]
            switched = False
            for by, sel in tab_selectors:
                try:
                    tabs = driver.find_elements(by, sel)
                    for tab in tabs:
                        try:
                            if tab.is_displayed():
                                driver.execute_script("arguments[0].click();", tab)
                                logging.info("已切换到二维码登录标签 (%s)", sel)
                                switched = True
                                break
                        except Exception:
                            continue
                    if switched:
                        break
                except Exception:
                    continue
            if not switched:
                logging.info("未点到二维码标签，尝试直接查找二维码区域")
        finally:
            try:
                driver.implicitly_wait(saved_wait)
            except Exception:
                pass
        time.sleep(self._step_wait)

    def _extract_login_qr_bytes(self, driver) -> Optional[bytes]:
        """从页面提取登录二维码 PNG；失败时回退整页截图，尽量保证能推送。"""
        img_selectors = [
            "//div[@class='sweepCodePic']//img",
            "//div[contains(@class,'sweepCode')]//img",
            "//div[contains(@class,'qr')]//img",
            "//img[contains(@src,'data:image')]",
        ]
        wait_s = min(15, max(5, self.DRIVER_IMPLICITY_WAIT_TIME // 4))
        for xpath in img_selectors:
            try:
                qr_el = WebDriverWait(driver, wait_s).until(
                    EC.visibility_of_element_located((By.XPATH, xpath))
                )
                logging.info("找到二维码图片元素: %s", xpath)
                img_src = (qr_el.get_attribute("src") or "").strip()
                if img_src.startswith("data:image") and "," in img_src:
                    return base64.b64decode(img_src.split(",", 1)[1])
                logging.info("二维码图片非 base64 格式, 使用元素截图")
                png = qr_el.screenshot_as_png
                if png:
                    return png
            except Exception:
                continue

        logging.warning("未定位到二维码 img，尝试整页截图作为兜底推送")
        try:
            png = driver.get_screenshot_as_png()
            if png:
                return png
        except Exception as exc:
            logging.warning("整页截图失败: %s", exc)
        return None

    def _qr_login(self, driver, reason: str = "扫码登录") -> bool:
        """扫码登录兜底：先发文字提醒，再取二维码推送图片，最后等待扫码。"""
        logging.info("切换到二维码登录模式")
        # 先发文字，避免取图失败/浏览器崩溃时用户完全收不到 webhook
        push_login_qrcode = None
        push_login_need_scan = None
        try:
            from notify import push_login_need_scan as _push_need, push_login_qrcode as _push_qr
            push_login_need_scan, push_login_qrcode = _push_need, _push_qr
        except Exception as exc:
            logging.warning("加载通知模块失败: %s", exc)

        if push_login_need_scan is not None:
            try:
                push_login_need_scan(reason=reason)
            except Exception as exc:
                logging.warning("扫码文字提醒推送失败: %s", exc)

        try:
            self._prepare_qr_login_page(driver)
            img_screenshot = self._extract_login_qr_bytes(driver)
        except Exception as exc:
            logging.error("准备扫码登录页或提取二维码失败: %s", exc)
            img_screenshot = None

        if not img_screenshot and push_login_need_scan is not None:
            try:
                push_login_need_scan(
                    reason=reason,
                    tip="获取二维码失败，请打开 Web 控制台或容器查看登录页截图",
                )
            except Exception as exc:
                logging.warning("取图失败告警推送异常: %s", exc)

        if img_screenshot:
            self._publish_login_qr(img_screenshot, reason, push_login_qrcode)
        else:
            logging.error("未能获取登录二维码图片，无法推送扫码图")

        wait_total = self.QR_CODE_LOGIN_WAIT_COUNT * self.QR_CODE_LOGIN_WAIT_TIME_INTERVAL_UNIT
        logging.info("等待扫码登录, 最长等待 %s 秒...", wait_total)
        for i in range(1, self.QR_CODE_LOGIN_WAIT_COUNT + 1):
            logging.info(
                "等待扫码... [%s/%s] (每 %ss 检查一次)",
                i, self.QR_CODE_LOGIN_WAIT_COUNT, self.QR_CODE_LOGIN_WAIT_TIME_INTERVAL_UNIT,
            )
            time.sleep(self.QR_CODE_LOGIN_WAIT_TIME_INTERVAL_UNIT)
            try:
                if driver.current_url != LOGIN_URL:
                    logging.info("扫码登录成功!")
                    return True
                error = self._get_error_message(
                    driver, "//div[@class='sweepCodePic']//div[@class='erwBg']//p"
                )
                # 页面码大约一分钟失效。配置的等待更长时，点图片换新码而不是直接失败
                if error and ("失效" in error or "重新获取" in error):
                    logging.info("二维码已失效，正在刷新，请扫新码")
                    fresh = self._refresh_login_qr(driver)
                    if fresh:
                        self._publish_login_qr(fresh, reason, push_login_qrcode)
                    continue
                if error:
                    logging.error("二维码登录失败: %s", error)
                    return False
            except Exception as exc:
                logging.error("等待扫码时浏览器异常: %s", exc)
                return False

        logging.warning("扫码登录超时, 未在规定时间内完成扫码")
        return False

    def _publish_login_qr(self, img_screenshot: bytes, reason: str, push_login_qrcode) -> None:
        """落盘并推送当前二维码。失效后必须换新图，否则扫到的是旧码。"""
        from const import get_data_dir
        qr_path = os.path.join(get_data_dir(), "login_qr_code.png")
        try:
            with open(qr_path, "wb") as f:
                f.write(img_screenshot)
            logging.info("二维码已保存到 %s, 请扫描登录", qr_path)
        except Exception as exc:
            logging.warning("保存二维码文件失败: %s", exc)
        if push_login_qrcode is None:
            return
        try:
            if push_login_qrcode(img_screenshot, reason=reason, with_text=False):
                logging.info("登录二维码已推送到通知渠道")
            else:
                logging.warning(
                    "登录二维码推送失败或未配置渠道，请检查 WEWORK_WEBHOOK_URL / PUSH_QRCODE_URL / Bark"
                )
        except Exception as exc:
            logging.warning("二维码推送失败 (不影响扫码登录): %s", exc)

    def _refresh_login_qr(self, driver) -> Optional[bytes]:
        """点失效二维码图片，让页面重新出码。"""
        driver.implicitly_wait(0)
        try:
            imgs = driver.find_elements(By.XPATH, "//div[contains(@class,'sweepCode')]//img")
            for img in imgs:
                try:
                    if img.is_displayed():
                        driver.execute_script("arguments[0].click();", img)
                        break
                except Exception:
                    continue
            time.sleep(self._step_wait)
            return self._extract_login_qr_bytes(driver)
        except Exception as exc:
            logging.warning("刷新二维码失败: %s", exc)
            return None
        finally:
            driver.implicitly_wait(self.DRIVER_IMPLICITY_WAIT_TIME)

    @staticmethod
    def _parse_user_names(raw: str) -> dict:
        """解析 USER_NAMES：「户号:名称,户号:名称」，忽略空项和格式不对的项，户号和名称两侧的空格、引号会被去掉。"""
        result = {}
        for pair in (raw or "").strip().strip('"\'').split(","):
            if ":" not in pair:
                continue
            uid, name = pair.split(":", 1)
            uid, name = uid.strip().strip('"\''), name.strip().strip('"\'')
            if uid and name:
                result[uid] = name
        return result

    def fetch(self) -> dict:
        """登录后仅查询每个户号的账户余额并发送通知。

        Returns:
            {"login": 是否登录成功, "error": 失败原因, "ok": [成功的户号],
             "failed": [失败的户号], "skipped": [跳过的户号]}
        """
        driver = None
        try:
            driver = self._get_webdriver()
            ErrorWatcher.instance().set_driver(driver)

            logging.info("WebDriver 已就绪")
            from notify import create_balance_notifier
            balance_notify = create_balance_notifier()

            reused = False
            user_id_list = []
            try:
                user_id_list = self._try_reuse_session(driver)
                reused = bool(user_id_list)
                if not reused:
                    self._perform_login(driver)
                    logging.info("登录成功! 当前页面: %s", driver.current_url)
                    browser_session.save_session(driver)
                    driver.get(BALANCE_URL)
                    time.sleep(self._step_wait)
                    logging.info("正在获取用户 ID 列表...")
                    user_id_list = self._get_user_ids(driver)
                else:
                    browser_session.save_session(driver)
            except Exception as e:
                logging.error(
                    f"浏览器异常退出: {e}，剩余重试次数 {self.RETRY_TIMES_LIMIT}")
                return {"login": False, "error": f"登录失败: {e}", "ok": [], "failed": [], "skipped": []}

            if not user_id_list:
                logging.error("获取用户 ID 列表失败")
                return {"login": True, "error": "获取用户 ID 列表失败", "ok": [], "failed": [], "skipped": []}

            self._user_id_order = list(user_id_list)
            ignored = set(self.IGNORE_USER_ID or [])
            active_users = [uid for uid in user_id_list if uid not in ignored]
            skipped_users = [uid for uid in user_id_list if uid in ignored]
            logging.info(
                "共获取到 %s 个用户: %s；忽略 %s；实际处理 %s（会话=%s）",
                len(user_id_list),
                _mask_user_ids(user_id_list),
                _mask_user_ids(skipped_users),
                _mask_user_ids(active_users),
                "复用" if reused else "新登录",
            )
            if not reused:
                time.sleep(self._step_wait)

            fetch_results = []
            failed_users = []

            for userid_index, user_id in enumerate(active_users):
                logging.info(f"===== 开始查询第 {userid_index + 1}/{len(active_users)} 个用户余额: {_mask_user_id(user_id)} =====")
                try:
                    # 每次重新打开余额页，确保页面数据不会停留在上一个户号
                    driver.get(BALANCE_URL)
                    time.sleep(self._step_wait)
                    self._wait_house_selector(driver, timeout=max(20, self._step_wait * 2))

                    logging.info(f"正在余额页切换到用户 [{_mask_user_id(user_id)}]...")
                    if not self._switch_to_user(driver, user_id, userid_index):
                        logging.warning(f"用户 [{_mask_user_id(user_id)}] 在余额页切换失败, 跳过")
                        failed_users.append(user_id)
                        continue

                    current_userid = self._poll_current_userid(driver, timeout=max(5, self._step_wait // 2))
                    if current_userid and current_userid != user_id:
                        logging.warning(
                            f"余额页户号仍为 {_mask_user_id(current_userid)}, 期望 {_mask_user_id(user_id)}, 跳过该用户"
                        )
                        failed_users.append(user_id)
                        continue

                    logging.info(f"当前用户: {_mask_user_id(current_userid or user_id)}, 开始查询账户余额...")
                    balance, enhanced_balance = self._fetch_balance(driver, user_id, userid_index)
                    if balance is None:
                        logging.warning(f"用户 [{_mask_user_id(user_id)}] 获取账户余额失败")
                        failed_users.append(user_id)
                        continue

                    user_name = self._user_name_map.get(user_id, "")
                    logging.info(f"用户 [{_mask_user_id(user_id)}] 账户余额: {balance} 元")

                    if balance_notify is not None:
                        try:
                            balance_notify(user_id, balance, user_name)
                        except Exception as exc:
                            logging.warning("[%s] 余额提醒推送异常: %s", _mask_user_id(user_id), exc)

                    fetch_results.append({
                        "user_id": user_id,
                        "user_name": self._user_name_map.get(user_id, user_id),
                        "balance": balance,
                        "enhanced_balance": enhanced_balance,
                    })
                    time.sleep(self._step_wait)
                except Exception as e:
                    logging.info(
                        f"用户 {_mask_user_id(user_id)} 余额查询失败: {e}"
                        + (", 继续处理下一个用户" if userid_index + 1 < len(active_users) else "")
                    )
                    failed_users.append(user_id)
                    continue

            logging.info("所有用户余额查询完成, 准备关闭浏览器")
            # 整轮结束后再落盘一次，刷新 session cookie / storage TTL
            if fetch_results:
                try:
                    browser_session.save_session(driver)
                except Exception as exc:
                    logging.warning("结束前保存会话失败 (非致命): %s", exc)
            return {"login": True, "error": "", "ok": [r["user_id"] for r in fetch_results],
                    "failed": failed_users, "skipped": skipped_users}
        finally:
            self._release_driver(driver)

    def _get_current_userid(self, driver) -> str:
        """读取当前页面户号：先看得见的户号下拉，再 Vue，最后 DOM / 源码。"""
        # 布局组件上的 cons 经常停在第一个户号，切户后不会变
        try:
            uid = vue_state.read_visible_house_id(driver)
            if uid:
                return uid
        except Exception:
            pass
        # 方式零：Vue（免拉整页 HTML，也避开隐式等待）
        try:
            uid = driver.execute_script("""
                const root = document.querySelector('#app') && document.querySelector('#app').__vue__;
                const seen = new Set();
                let hit = '';
                const take = (vm) => {
                  if (!vm || seen.has(vm) || hit) return;
                  seen.add(vm);
                  const bag = vm.$data || {};
                  const cand = [
                    bag.selectValue,
                    bag.cons && (bag.cons.consNo_dst || bag.cons.consNo),
                    bag.consInfo && (bag.consInfo.consNo_dst || bag.consInfo.consNo),
                    bag.stepObj && bag.stepObj.consNo,
                  ];
                  for (const c of cand) {
                    const s = String(c || '').trim();
                    if (/^\\d{10,13}$/.test(s)) { hit = s; return; }
                  }
                  (vm.$children || []).forEach(take);
                };
                if (root) take(root);
                return hit;
            """) or ""
            if uid:
                return str(uid).strip()
        except Exception:
            pass

        try:
            driver.implicitly_wait(0)
            # 方式一：houseNum 区域
            try:
                for span in driver.find_elements(By.CSS_SELECTOR, ".houseNum li.righ span, .houseNum .righ span"):
                    matches = re.findall(r"\b\d{13}\b", span.text or "")
                    if matches:
                        return matches[-1]
            except Exception:
                pass
            # 方式二：el-select 当前值（偶有明文户号）
            try:
                for inp in driver.find_elements(By.CSS_SELECTOR, ".houseNum .el-select .el-input__inner"):
                    matches = re.findall(r"\b\d{13}\b", inp.get_attribute("value") or inp.text or "")
                    if matches:
                        return matches[-1]
            except Exception:
                pass
            # 方式三：页面源码正则
            try:
                page_source = driver.page_source or ""
                match = re.search(r"用电户号[:：\s]*([0-9]{13})", page_source)
                if match:
                    return match.group(1)
                ids = re.findall(r"\b(\d{13})\b", page_source)
                if ids:
                    return ids[0]
            except Exception:
                pass
        finally:
            driver.implicitly_wait(self.DRIVER_IMPLICITY_WAIT_TIME)
        return ""

    def _wait_house_selector(self, driver, timeout: int = 25) -> bool:
        """等待户号下拉或 Vue dataLists/selectValue 就绪（整页加载后控件常晚于 URL）。"""
        driver.implicitly_wait(0)
        try:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                # Vue 已有户号列表或当前户号即可继续
                try:
                    ready = driver.execute_script("""
                        const root = document.querySelector('#app') && document.querySelector('#app').__vue__;
                        const seen = new Set();
                        let ok = false;
                        const take = (vm) => {
                          if (!vm || seen.has(vm) || ok) return;
                          seen.add(vm);
                          const bag = vm.$data || {};
                          if (Array.isArray(bag.dataLists) && bag.dataLists.length) ok = true;
                          const sv = String(bag.selectValue || '').trim();
                          if (/^\\d{10,13}$/.test(sv)) ok = true;
                          (vm.$children || []).forEach(take);
                        };
                        if (root) take(root);
                        return ok;
                    """)
                    if ready:
                        return True
                except Exception:
                    pass
                if driver.find_elements(By.CSS_SELECTOR, ".houseNum .el-select .el-input__inner"):
                    return True
                if driver.find_elements(By.CSS_SELECTOR, ".el-dropdown"):
                    return True
                time.sleep(0.5)
            logging.warning("等待户号选择器超时 (%ss)", timeout)
            return False
        finally:
            driver.implicitly_wait(self.DRIVER_IMPLICITY_WAIT_TIME)

    def _poll_current_userid(self, driver, timeout: int = 8) -> str:
        """页面刚打开时 Vue/DOM 可能尚未填户号，短轮询再读。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            uid = self._get_current_userid(driver)
            if uid:
                return uid
            time.sleep(0.5)
        return self._get_current_userid(driver) or ""

    def _set_session_user(self, driver, user_id: str) -> None:
        """尝试将会话中的当前户号写入 storage / Vue state"""
        try:
            driver.execute_script("""
                const uid = arguments[0];
                for (const key of ['consNo', 'cons_no', 'selectedConsNo', 'userNo', 'houseNo']) {
                  try { sessionStorage.setItem(key, uid); } catch (e) {}
                  try { localStorage.setItem(key, uid); } catch (e) {}
                }
                for (const el of document.querySelectorAll('*')) {
                  let vm = el.__vue__;
                  while (vm) {
                    if (vm.consInfoobj && typeof vm.consInfoobj === 'object') vm.consInfoobj.consNo = uid;
                    if (vm.consInfo && typeof vm.consInfo === 'object') vm.consInfo.consNo = uid;
                    vm = vm.$parent;
                  }
                }
            """, user_id)
        except Exception as e:
            logging.debug(f"写入会话户号失败: {e}")

    SWITCH_USER_ATTEMPTS = 3

    def _switch_to_user(self, driver, user_id: str, userid_index: int = 0) -> bool:
        """切换到指定户号。全程隐式等待归零，避免 find_elements 空等 60s。

        下拉框偶尔加载不出选项（0 个），此时刷新当前页面重试，最多 SWITCH_USER_ATTEMPTS 次。
        """
        # 刚打开页面时户号常为空，短轮询；已是目标户则免点下拉
        current = self._poll_current_userid(driver, timeout=max(6, min(self._step_wait, 10)))
        if current == user_id:
            logging.info(f"用户 [{_mask_user_id(user_id)}] 已是当前选中用户, 无需切换")
            self._set_session_user(driver, user_id)
            return True

        for attempt in range(1, self.SWITCH_USER_ATTEMPTS + 1):
            if attempt > 1:
                logging.info(
                    f"用户下拉框没有选项, 刷新页面后重试切换 [{_mask_user_id(user_id)}] "
                    f"(第 {attempt}/{self.SWITCH_USER_ATTEMPTS} 次)"
                )
                driver.refresh()
                time.sleep(self._step_wait)
                self._wait_house_selector(driver, timeout=max(20, self._step_wait * 2))
                if self._poll_current_userid(driver, timeout=max(5, self._step_wait // 2)) == user_id:
                    logging.info(f"用户 [{_mask_user_id(user_id)}] 已是当前选中用户, 无需切换")
                    self._set_session_user(driver, user_id)
                    return True
            else:
                self._wait_house_selector(driver, timeout=max(15, self._step_wait))
            result = self._switch_to_user_once(driver, user_id, userid_index)
            if result is not None:
                if result:
                    self._set_session_user(driver, user_id)
                else:
                    self._save_debug_snapshot(driver, f"switch_{user_id}")
                return result

        logging.warning(f"切换用户 [{_mask_user_id(user_id)}] 失败: 重试 {self.SWITCH_USER_ATTEMPTS} 次下拉框仍没有选项")
        self._save_debug_snapshot(driver, f"switch_{user_id}")
        return False

    def _house_option_label(self, user_id: str) -> str:
        """网站下拉上的户名。USER_NAMES 自定义名不会出现在选项里。"""
        label = (self._option_label_map.get(user_id) or "").strip()
        if label:
            return label
        if user_id not in self._user_names_from_config:
            return (self._user_name_map.get(user_id) or "").strip()
        return ""

    def _confirm_house(self, driver, user_id: str) -> bool:
        """等到可见户号变成目标。剩余时间继续留给页面刷新数据，不把步骤等待改短。"""
        deadline = time.monotonic() + self._step_wait
        ok = False
        while time.monotonic() < deadline:
            if self._get_current_userid(driver) == user_id:
                ok = True
                break
            time.sleep(0.4)
        if not ok:
            return False
        remain = deadline - time.monotonic()
        if remain > 0:
            time.sleep(remain)
        return True

    def _activate_option(self, driver, opt) -> None:
        """点 el-option 的组件方法。只 dispatch click 时，Element 往往不改选中值。"""
        driver.execute_script("""
            const el = arguments[0];
            const vm = el && el.__vue__;
            if (vm && typeof vm.selectOptionClick === 'function') {
              vm.selectOptionClick();
              return;
            }
            el.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true, view: window}));
            el.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true, view: window}));
            el.click();
        """, opt)

    def _vue_switch_house(self, driver, user_id: str, label: str) -> bool:
        result = vue_state.switch_visible_house(driver, user_id, label)
        if not result or not result.get("ok"):
            reason = (result or {}).get("reason") or "empty"
            labels = (result or {}).get("labels")
            if reason != "empty-options":
                logging.info("Vue 切户未执行 (%s)%s", reason, f" 选项数量={len(labels) if labels else 0}")
            return False
        if self._confirm_house(driver, user_id):
            logging.info(
                "已通过 Vue 切换到用户 [%s] (via=%s)",
                _mask_user_id(user_id),
                result.get("via"),
            )
            return True
        logging.info(
            "Vue 切户调用后户号仍是 %s（期望 %s）",
            _mask_user_id(self._get_current_userid(driver)) or "未知",
            _mask_user_id(user_id),
        )
        return False

    def _wait_user_options(self, driver, timeout: int):
        """等待展开后的用户下拉。关掉的副本也挂在 body 上，点它不会改当前户号。"""
        deadline = time.monotonic() + timeout
        while True:
            options = []
            for o in driver.find_elements(By.CSS_SELECTOR, ".el-select-dropdown__item"):
                try:
                    if not o.is_displayed():
                        continue
                except Exception:
                    continue
                if re.match(r"^\d{4}$", self._option_text(driver, o).strip()):
                    continue
                options.append(o)
            if options or time.monotonic() >= deadline:
                return options
            time.sleep(0.5)

    def _switch_to_user_once(self, driver, user_id: str, userid_index: int):
        """尝试切换一次。返回 True 成功；False 有选项但没切换成功；None 下拉框没有选项（可重试）。"""
        label = self._house_option_label(user_id)
        dropdown_index = vue_state.dropdown_index(self._user_id_order, user_id, userid_index)

        driver.implicitly_wait(0)
        try:
            for btn in driver.find_elements(By.CLASS_NAME, "button_confirm"):
                try:
                    driver.execute_script("arguments[0].click();", btn)
                    time.sleep(0.5)
                except Exception:
                    pass

            logging.info(
                "切换 [%s] 前可见户号=%s, 网站户名=%s, 下拉索引=%s",
                _mask_user_id(user_id),
                _mask_user_id(self._get_current_userid(driver)) or "未知",
                _mask_name(label) or "无",
                dropdown_index,
            )
            if self._vue_switch_house(driver, user_id, label):
                return True

            # options 要等下拉挂上才注册；展开后再走一次 Vue
            select_inputs = []
            deadline = time.monotonic() + max(15, self._step_wait)
            while time.monotonic() < deadline:
                select_inputs = driver.find_elements(
                    By.CSS_SELECTOR, ".houseNum .el-select .el-input__inner"
                )
                if select_inputs:
                    break
                time.sleep(0.5)
            if not select_inputs:
                logging.warning("未找到 el-select 用户下拉框")
                return None

            driver.execute_script("arguments[0].click();", select_inputs[0])
            time.sleep(self._step_wait)
            if self._vue_switch_house(driver, user_id, label):
                return True

            user_options = self._wait_user_options(driver, timeout=max(12, self._step_wait))
            logging.info(f"用户下拉框共 {len(user_options)} 个可见用户选项")
            if not user_options:
                return None

            chosen = []
            seen = set()
            for opt in user_options:
                if not vue_state.option_is_exact(self._option_text(driver, opt), user_id, label):
                    continue
                if opt.id in seen:
                    continue
                seen.add(opt.id)
                chosen.append(opt)
            if (
                not chosen
                and 0 <= dropdown_index < len(user_options)
                and user_options[dropdown_index].id not in seen
            ):
                chosen.append(user_options[dropdown_index])

            for opt in chosen:
                self._activate_option(driver, opt)
                if self._confirm_house(driver, user_id):
                    logging.info(f"已切换到用户 [{_mask_user_id(user_id)}] (标签={_mask_name(self._option_text(driver, opt))})")
                    return True

            # 新逻辑失败时，回退到原先 DOM 点选（户名包含匹配 / 全量列表索引）
            if self._switch_to_user_legacy_once(driver, user_id, dropdown_index, label):
                return True

            texts = [self._option_text(driver, o) for o in user_options]
            logging.warning(
                f"切换用户 [{_mask_user_id(user_id)}] 失败, 当前户号={_mask_user_id(self._get_current_userid(driver)) or '未知'}, "
                f"索引={dropdown_index}, 可选数量={len(texts)}"
            )
            return False
        except Exception as e:
            logging.warning(f"切换用户 [{_mask_user_id(user_id)}] 异常: {e}")
            return False
        finally:
            driver.implicitly_wait(self.DRIVER_IMPLICITY_WAIT_TIME)

    def _switch_to_user_legacy_once(self, driver, user_id: str, userid_index: int, label: str = "") -> bool:
        """原先默认切户：打开下拉后按户号/户名包含匹配，再按索引点选。"""
        user_name = self._user_name_map.get(user_id, "")
        option_label = (label or self._option_label_map.get(user_id, "") or "").strip()

        options = self._open_user_selector_and_get_options(driver)
        if not options:
            select_inputs = driver.find_elements(
                By.CSS_SELECTOR, ".houseNum .el-select .el-input__inner"
            )
            if not select_inputs:
                logging.info("切户兜底：未找到下拉选项")
                return False
            driver.execute_script("arguments[0].click();", select_inputs[0])
            time.sleep(self._step_wait)
            options = [
                o for o in driver.find_elements(By.CSS_SELECTOR, ".el-select-dropdown__item")
                if not re.match(r"^\d{4}$", self._option_text(driver, o).strip())
            ]
        if not options:
            logging.info("切户兜底：下拉仍无选项")
            return False

        logging.info("切户兜底：使用原先 DOM 点选，共 %s 个选项", len(options))

        def _legacy_match(text: str) -> bool:
            if user_id in text or user_id in re.findall(r"\b\d{13}\b", text):
                return True
            if option_label and (
                text.strip() == option_label or option_label in text
            ):
                return True
            if user_name and user_name in text:
                return True
            return False

        for opt in options:
            text = self._option_text(driver, opt)
            if not _legacy_match(text):
                continue
            driver.execute_script("arguments[0].click();", opt)
            if self._confirm_house(driver, user_id):
                logging.info("已通过兜底逻辑切换到用户 [%s] (%s)", _mask_user_id(user_id), _mask_name(text))
                return True

        if 0 <= userid_index < len(options):
            driver.execute_script("arguments[0].click();", options[userid_index])
            if self._confirm_house(driver, user_id):
                logging.info("已通过兜底索引 %s 切换到用户 [%s]", userid_index, _mask_user_id(user_id))
                return True
        return False

    def _save_debug_snapshot(self, driver, name: str) -> None:
        """保存截图和页面源码，便于排查（保存在 data/errors/screenshots/ 下）。"""
        try:
            folder = ErrorWatcher.instance().screenshot_dir
        except Exception:
            return
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_name = _mask_user_id(name.split("_")[-1]) if "_" in name else name
        base = os.path.join(folder, f"{name.rsplit('_', 1)[0]}_{safe_name}_{stamp}")
        try:
            driver.save_screenshot(base + ".png")
            with open(base + ".html", "w", encoding="utf-8") as f:
                f.write(driver.page_source or "")
            logging.warning(f"已保存排查用截图和页面源码: {base}.png / .html")
        except Exception as e:
            logging.warning(f"保存排查截图失败: {e}")

    def _open_user_selector_and_get_options(self, driver):
        """打开用户选择下拉框并返回可见选项"""
        triggers = [
            (By.CSS_SELECTOR, ".houseNum .el-select .el-input__inner"),
            (By.XPATH, "//div[@class='el-dropdown']/span"),
            (By.XPATH, "//span[contains(normalize-space(.), '切换用户')]"),
            (By.XPATH, "//div[contains(@class,'houseNum')]//span[contains(@class,'el-input__suffix')]"),
        ]
        for by, selector in triggers:
            try:
                trigger = WebDriverWait(driver, 2).until(EC.element_to_be_clickable((by, selector)))
                driver.execute_script("arguments[0].click();", trigger)
                time.sleep(1)
                options = self._get_visible_user_options(driver)
                if options:
                    return options
            except Exception:
                continue
        return []

    def _option_text(self, driver, opt):
        text = opt.text.strip()
        if not text:
            text = driver.execute_script(
                "return arguments[0].innerText || arguments[0].textContent || '';", opt
            ).strip()
        return text

    def _get_visible_user_options(self, driver):
        """获取可见的用户下拉选项（兼容 el-dropdown 和 el-select）"""
        return [
            option
            for option in driver.find_elements(
                By.XPATH,
                "//ul[contains(@class,'el-dropdown-menu')]//li"
                " | //div[contains(@class,'el-select-dropdown')]//li"
                " | //li[contains(@class,'el-select-dropdown__item')]",
            )
            if option.is_displayed()
            and "is-disabled" not in (option.get_attribute("class") or "")
            and "disabled" not in (option.get_attribute("class") or "")
        ]

    def _get_user_ids(self, driver, wait_house: bool = True):
        """获取用户 ID 列表。优先 Vue dataLists，失败再 el-dropdown / el-select / 源码正则。
        同时收集用户名映射。wait_house=False 供会话复用等已等过控件的调用方。"""
        try:
            # 方式零：Vue dataLists（余额页常见，免点开下拉）
            try:
                # 刚进页时 dataLists 可能尚未注入，短等再扫
                if wait_house:
                    self._wait_house_selector(driver, timeout=max(12, self._step_wait))
                components = vue_state.selected_vue_data(driver)
                vue_users = vue_state.normalize_user_list(components)
                if vue_users:
                    userid_list = []
                    for item in vue_users:
                        uid = item["user_id"]
                        userid_list.append(uid)
                        name = (item.get("user_name") or "").strip()
                        label = (item.get("label") or name or uid).strip()
                        if label:
                            self._option_label_map[uid] = label
                        if name and uid not in self._user_name_map:
                            self._user_name_map[uid] = name
                            logging.info(f"从 Vue dataLists 获取到用户名: {_mask_user_id(uid)} -> {_mask_name(name)}")
                    logging.info(f"从 Vue dataLists 获取到 {len(userid_list)} 个用户: {_mask_user_ids(userid_list)}")
                    return userid_list
            except Exception as e:
                logging.debug(f"Vue dataLists 获取户号失败, 尝试 DOM: {e}")

            # 方式一：经典方式 - 从 el-dropdown 下拉框获取
            time.sleep(self._step_wait)
            dropdowns = driver.find_elements(By.CLASS_NAME, 'el-dropdown')
            if dropdowns:
                self._click_button(driver, By.XPATH, "//div[@class='el-dropdown']/span")
                time.sleep(self._step_wait)
                try:
                    target = driver.find_element(By.CLASS_NAME, "el-dropdown-menu.el-popper").find_element(By.TAG_NAME, "li")
                    WebDriverWait(driver, 10).until(EC.visibility_of(target))
                    WebDriverWait(driver, 10).until(
                        EC.text_to_be_present_in_element((By.XPATH, "//ul[@class='el-dropdown-menu el-popper']/li"), ":"))
                    time.sleep(self._step_wait)
                    userid_elements = driver.find_element(By.CLASS_NAME, "el-dropdown-menu.el-popper").find_elements(By.TAG_NAME, "li")
                    userid_list = []
                    for element in userid_elements:
                        el_text = element.text.strip()
                        matches = re.findall("[0-9]+", el_text)
                        if matches:
                            uid = matches[-1]
                            userid_list.append(uid)
                            self._option_label_map[uid] = el_text
                            # 从文本中提取用户名（格式如 "户号:用户名" 或 "户号 用户名"）
                            name = el_text.replace(uid, "").strip().lstrip(":").strip()
                            if name and uid not in self._user_name_map:
                                self._user_name_map[uid] = name
                                logging.info(f"从 el-dropdown 获取到用户名: {_mask_user_id(uid)} -> {_mask_name(name)}")
                    if userid_list:
                        logging.info(f"从 el-dropdown 获取到 {len(userid_list)} 个用户: {_mask_user_ids(userid_list)}")
                        return userid_list
                except Exception as e:
                    logging.debug(f"el-dropdown 获取失败, 尝试其他方式: {e}")

            # 方式二：从 el-select 下拉框获取（余额页面）
            try:
                select_inputs = driver.find_elements(By.CSS_SELECTOR, ".houseNum .el-select .el-input__inner")
                if not select_inputs:
                    driver.get(BALANCE_URL)
                    time.sleep(self._step_wait * 2)
                    select_inputs = driver.find_elements(By.CSS_SELECTOR, ".houseNum .el-select .el-input__inner")

                if select_inputs:
                    driver.execute_script("arguments[0].click();", select_inputs[0])
                    time.sleep(self._step_wait)

                    options = driver.find_elements(By.CSS_SELECTOR, ".el-select-dropdown__item")
                    userid_list = []
                    for opt in options:
                        # 尝试多种方式获取选项文本
                        text = opt.text.strip()
                        if not text:
                            text = driver.execute_script("return arguments[0].innerText || arguments[0].textContent || '';", opt).strip()
                        if re.match(r'^\d{4}$', text):
                            continue
                        driver.execute_script("arguments[0].click();", opt)
                        time.sleep(self._step_wait)
                        try:
                            current_id = self._get_current_userid(driver)
                            if current_id and current_id not in userid_list:
                                userid_list.append(current_id)
                                if text:
                                    self._option_label_map[current_id] = text
                                if text and current_id not in self._user_name_map:
                                    self._user_name_map[current_id] = text
                                logging.info(f"从 el-select 获取到用户: {_mask_user_id(current_id)} ({_mask_name(text)})")
                        except Exception:
                            pass
                        select_inputs = driver.find_elements(By.CSS_SELECTOR, ".houseNum .el-select .el-input__inner")
                        if select_inputs:
                            driver.execute_script("arguments[0].click();", select_inputs[0])
                            time.sleep(self._step_wait)

                    if userid_list:
                        logging.info(f"从 el-select 获取到 {len(userid_list)} 个用户: {_mask_user_ids(userid_list)}")
                        return userid_list
            except Exception as e:
                logging.debug(f"el-select 获取失败: {e}")

            # 方式三：从页面源码正则匹配所有13位户号
            page_source = driver.page_source or ""
            all_ids = list(set(re.findall(r'\b(\d{13})\b', page_source)))
            if all_ids:
                logging.info(f"从页面源码正则匹配到 {len(all_ids)} 个用户: {_mask_user_ids(all_ids)}")
                return all_ids

            logging.error("所有方式均未能获取用户 ID 列表")
            return []
        except Exception as e:
            logging.error(f"获取用户 ID 列表异常: {e}")
            return []

    def _fetch_balance(self, driver, user_id: str, userid_index: int) -> tuple[Optional[float], Optional[dict]]:
        """在余额页面获取指定户号余额，优先 Vue state 并校验户号。"""
        current = self._get_current_userid(driver)
        if current != user_id:
            logging.warning(
                f"[{_mask_user_id(user_id)}] 余额页当前户号={_mask_user_id(current) or '未知'}, 正在重新切换..."
            )
            if not self._switch_to_user(driver, user_id, userid_index):
                logging.error(f"[{_mask_user_id(user_id)}] 余额页切换用户失败")
                return None, None
            current = self._get_current_userid(driver)
            if current and current != user_id:
                logging.error(f"[{_mask_user_id(user_id)}] 余额页户号仍为 {_mask_user_id(current)}, 无法读取余额")
                return None, None

        enhanced_balance = None
        try:
            components = vue_state.selected_vue_data(driver)
            enhanced_balance = vue_state.normalize_balance(components)
            elec_bal = vue_state.normalize_electric_balance(components, expected_user_id=user_id)
            if elec_bal.get("user_mismatch"):
                logging.warning(
                    f"[{_mask_user_id(user_id)}] Vue 余额数据户号={_mask_user_id(elec_bal.get('user_id'))} 与目标不一致, 忽略 Vue 余额"
                )
            elif elec_bal.get("balance") is not None:
                balance = float(elec_bal["balance"])
                logging.info(f"[{_mask_user_id(user_id)}] 从 Vue state 获取余额: {balance} 元")
                if enhanced_balance and not enhanced_balance.get("user_id"):
                    enhanced_balance["user_id"] = elec_bal.get("user_id")
                return balance, enhanced_balance
        except Exception as e:
            logging.warning(f"[{_mask_user_id(user_id)}] Vue state 余额获取失败: {e}")

        balance = self._get_electric_balance(driver)
        if balance is not None:
            logging.info(f"[{_mask_user_id(user_id)}] 从 DOM 获取余额: {balance} 元")
        return balance, enhanced_balance

    def _get_electric_balance(self, driver):
        """从 DOM 提取账户余额（统一取「账户余额」字段，不分预付费/后付费）。

        页面结构（预付费/后付费一致）：
          <p class="balance_title">账户余额：<span>23.00</span>元</p>
        应交金额是另一个字段，不能当余额用。
        """
        try:
            # 优先：找含「账户余额」的 balance_title，提取数字
            try:
                el = driver.find_element(
                    By.XPATH,
                    "//p[contains(@class, 'balance_title') and contains(text(), '账户余额')]",
                )
                balance_text = re.sub(r"[^\d.]", "", el.text)
                if balance_text:
                    return float(balance_text)
            except Exception:
                pass

            # 回退：旧版预付费页面 .cff8 class
            balance_text = driver.find_element(By.CLASS_NAME, "cff8").text
            balance = balance_text.replace("元", "")
            if "欠费" in balance_text:
                return -float(balance)
            return float(balance)
        except Exception as e:
            logging.error(f"获取余额失败: {e}")
            return None


def describe_fetch_result(result) -> tuple:
    """
    把 DataFetcher.fetch() 的返回值转换为 (状态, 说明)，供定时同步和手动同步记录结果。
    状态为 success / partial / failed：
      - 登录失败、取不到户号、所有户号都失败、没有可同步的户号 → failed
      - 部分户号失败（其余成功）→ partial，说明中列出失败的户号
      - 全部成功 → success
    """
    if not result:
        return "failed", "同步异常结束"
    if not result.get("login"):
        return "failed", result.get("error") or "登录失败"
    ok, failed = result.get("ok") or [], result.get("failed") or []
    if result.get("error") and not ok:
        return "failed", result["error"]
    if ok and not failed:
        return "success", f"同步完成：{len(ok)} 户"
    if ok:
        return "partial", f"部分完成：成功 {len(ok)} 户，失败 {len(failed)} 户"
    return "failed", f"所有户号都获取失败（{len(failed)} 户）" if failed else "没有可同步的户号"