import os, random, time, requests, hashlib, json, base64, threading, msvcrt

# ===================== 配置区 =====================
DEBUG_SHOW_RAW = False        # 正式抢票务必关闭，防止日志锁阻塞
CROWD_THRESHOLD = 50
SECRET_SUFFIX = "<SECRET_SUFFIX_PLACEHOLDER>"
ACCOUNT_FILE = "account.json"
WORKER_COUNT = 3             # 单账号并发线程数
ASSIST_LIMIT = 3             # 同一账号最多同时在线协助设备数

# 核心分发/调度接口（与授权器 get_api_core 同一地址，账号池动作走 ?action=xxx）
CORE_API_URL = "http://YOUR-SERVER-HOST/get_core.php"

# 巨量代理（也可在登录时输入保存到 account.json）
JULIANG_API_URL = ""
PROXY_EXPIRE_ADVANCE = 5
PROXY_FETCH_TIMEOUT = (5, 8)    # 代理API请求超时(connect, read)
REQUEST_TIMEOUT = (3, 5)        # 抢票请求超时(connect, read)

answer_bank = {"1":[2],"2":[4],"3":[8],"4":[12],"6":[18],"8":[22],"11":[32],"15":[47],
    "21":[61],"22":[66],"23":[68],"24":[72],"25":[75],"26":[80],"27":[83],"28":[87]}

# 账号状态（与服务端表 cppxiezhu.status 保持一致）
ST_PENDING = "pending"
ST_RUNNING = "running"
ST_SUCCESS = "success"
ST_FAILED  = "failed"

# 授权器 exec 作用域内的凭证（本地独立运行时为空，回退本地模式）
KEY = globals().get("KEY", "")
DEVICE_ID = globals().get("DEVICE_ID", "")
# ==================================================


# ===================== 巨量代理管理器 =====================
class JuliangProxyManager:
    def __init__(self, api_url=""):
        self.api_url = api_url
        self.current_proxy = None
        self.proxy_expire_time = 0.0
        self._lock = threading.Lock()

    def is_configured(self):
        return bool(self.api_url and self.api_url.strip())

    def set_api_url(self, api_url):
        self.api_url = api_url

    def fetch_proxy(self):
        if not self.is_configured():
            return None
        try:
            url = self.api_url + ("&" if "?" in self.api_url else "?") + f"_t={int(time.time()*1000)}"
            data = requests.get(url, timeout=PROXY_FETCH_TIMEOUT).json()
            if data.get("code") != 200:
                print(f"[代理] API错误: {data.get('msg','未知')}")
                return None
            proxy_list = data.get("data", {}).get("proxy_list", [])
            if not proxy_list:
                print("[代理] 未获取到代理")
                return None
            s = proxy_list[0]
            parts = s.split(",")
            if len(parts) < 2:
                print(f"[代理] 格式异常: {s}")
                return None
            ip_port = parts[0].split(":")
            remain_parts = parts[1].split(":")
            if len(ip_port) < 2 or len(remain_parts) < 3:
                print(f"[代理] 解析失败: {s}")
                return None
            ip, port = ip_port[0], ip_port[1]
            ip_remain = int(remain_parts[0])
            user, password = remain_parts[1], remain_parts[2]
            proxy_url = f"socks5://{user}:{password}@{ip}:{port}"
            proxy_dict = {"http": proxy_url, "https": proxy_url}
            with self._lock:
                self.current_proxy = proxy_dict
                self.proxy_expire_time = time.time() + ip_remain
            print(f"[代理] 新代理: {ip}:{port}，有效期{ip_remain}秒")
            return proxy_dict
        except Exception as e:
            print(f"[代理] 获取失败: {e}")
            return None

    def test_proxy(self):
        proxy = self.fetch_proxy()
        if not proxy:
            return False
        try:
            start = time.time()
            r = requests.get("https://cp.allcpp.cn/", proxies=proxy, timeout=8)
            print(f"[代理测试] 成功！延迟: {(time.time()-start)*1000:.0f}ms")
            return True
        except Exception as e:
            print(f"[代理测试] 失败: {e}")
            return False


# ===================== 工具函数 =====================
def get_time():
    try:
        return int(requests.get("http://api.m.taobao.com/rest/api3.do?api=mtop.common.getTimestamp", timeout=1).json()['data']['t'])
    except:
        return int(time.time() * 1000)

def check_esa_ratelimit(text, code):
    return code == 403 and "Denied by http_ratelimit" in text

def log(msg):
    with print_lock:
        print(msg)

def mask_account(acc):
    s = str(acc)
    if len(s) >= 7:
        return s[:3] + "****" + s[-4:]
    return "***"

def parse_indexes(raw):
    """把 '1,3,4' 解析为 0 基索引列表；空则返回 [0]。"""
    idx = []
    for x in str(raw).split(","):
        x = x.strip()
        if x.isdigit():
            idx.append(int(x) - 1)
    return idx or [0]


# ===================== 全局对象 =====================
session = requests.Session()
print_lock = threading.Lock()
stat_lock = threading.Lock()

real_attempts = 0
proxy_manager = JuliangProxyManager(JULIANG_API_URL)
SECRET_PREFIX = ""

login_headers = {"User-Agent": "okhttp/3.14.7", "appHeader": "mobile",
                 "Content-Type": "application/x-www-form-urlencoded"}
headers = {"User-Agent": "okhttp/3.14.7", "appHeader": "mobile", "equipmentType": "1",
    "deviceVersion": "35", "deviceSpec": "jiushangchupinbishujingpin", "appVersion": "3.26.4", "mobileSource": "android"}


# ===================== 本地账号读写 =====================
def save_account(phone, pwd, juliang_api_url="", notify_key=""):
    with open(ACCOUNT_FILE, "w", encoding="utf-8") as f:
        json.dump({"phone": phone, "pwd": pwd, "juliang_api_url": juliang_api_url,
                   "notify_key": notify_key}, f, ensure_ascii=False, indent=2)

def load_account():
    if not os.path.exists(ACCOUNT_FILE):
        return None
    try:
        with open(ACCOUNT_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except:
        return None

def _generate_sign(payload):
    try:
        s = f"{SECRET_PREFIX}{payload['timeStamp']}{payload['nonce']}{payload['ticketTypeId']}{SECRET_SUFFIX}"[::-1].upper()
        return hashlib.md5(s.encode()).hexdigest()
    except:
        return ""


# ===================== 云端账号池客户端 =====================
class CloudPoolClient:
    """对接 get_core.php 内的账号池动作；凭证复用激活码 KEY + device_id。"""

    def __init__(self, base, key, device_id, node):
        self.base = base.rstrip("/")
        self.key = key
        self.device_id = device_id
        self.node = node
        self.timeout = (5, 10)
        self.http = requests.Session()

    def _post(self, action, payload):
        body = dict(payload)
        body["key"] = self.key
        body["device_id"] = self.device_id
        body["node"] = self.node
        r = self.http.post(self.base + "?action=" + action,
                           json=body, timeout=self.timeout)
        return r.json()

    def add(self, account, pwd, event_id, ticket_type_id, purchaser_ids, sell_end_time, notify_key=""):
        return self._post("add", {
            "account": account, "pwd": pwd, "event_id": event_id,
            "ticket_type_id": ticket_type_id, "purchaser_ids": purchaser_ids,
            "sell_end_time": sell_end_time, "notify_key": notify_key,
        })

    def claim(self, limit=1):
        return self._post("claim", {"limit": limit})

    def mark_running(self, account):
        return self._post("mark_running", {"account": account})

    def report(self, account, status, order=""):
        return self._post("report", {"account": account, "status": status, "order": order})

    def release(self, account):
        return self._post("release", {"account": account})

    def query(self, account):
        return self._post("query", {"account": account})

    def stats(self):
        r = self.http.get(self.base + "?action=stats",
                          params={"key": self.key, "device_id": self.device_id},
                          timeout=self.timeout)
        return r.json()


# ===================== 登录 / 答题 / 用户信息 =====================
def fetch_sendkey_via_qr(timeout_rounds=120):
    """Server酱扫码登录获取 SendKey；弹出二维码窗口，扫码成功/超时自动关闭。
    成功返回 key，失败/超时/缺依赖返回 None。"""
    try:
        import qrcode
        import tkinter as tk
        from PIL import ImageTk
    except Exception as e:
        log(f"[通知] 缺少扫码依赖(qrcode/tkinter/PIL)，无法扫码: {e}")
        return None

    sct_base = "https://sctapi.ftqq.com"
    sct_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36",
        "Origin": "https://sct.ftqq.com",
        "Referer": "https://sct.ftqq.com/",
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
    }
    try:
        r = requests.post(sct_base + "/auth/ftj/qr", headers=sct_headers, timeout=10)
        qr = r.json().get("data") or {}
        token = qr.get("token")
        claim_key = qr.get("claim_key")
        qr_url = qr.get("qr_url")
        if not token or not qr_url:
            log("[通知] 获取登录二维码失败")
            return None

        qr_obj = qrcode.QRCode(border=1, box_size=10,
                               error_correction=qrcode.constants.ERROR_CORRECT_M)
        qr_obj.add_data(qr_url)
        qr_obj.make(fit=True)
        pil_img = qr_obj.make_image(fill_color="black", back_color="white").convert("RGB")

        status = {"sendkey": None, "nickname": "", "closed": False, "expired": False}

        root = tk.Tk()
        root.title("打开微信关注公众号接收抢票通知")
        root.resizable(False, False)
        tk_img = ImageTk.PhotoImage(pil_img)
        tk.Label(root, image=tk_img, padx=18, pady=14).pack()
        tk.Label(root, text="扫码后自动绑定，无需其他操作", padx=18, pady=8).pack()

        def close_window():
            if status["closed"]:
                return
            status["closed"] = True
            try:
                root.destroy()
            except Exception:
                pass

        def poll_worker():
            for _ in range(timeout_rounds):
                if status["closed"]:
                    return
                try:
                    p = requests.post(sct_base + "/auth/ftj/poll", headers=sct_headers,
                                      data={"token": token, "claim_key": claim_key}, timeout=10)
                    data = p.json().get("data") or {}
                    pstatus = data.get("status")
                    if pstatus == "authenticated":
                        user = data.get("user") or {}
                        status["sendkey"] = user.get("sendkey")
                        status["nickname"] = user.get("nickname") or ""
                        break
                    if pstatus == "pending_bind":
                        # 新号待绑定：自动创建新版账号
                        pending_token = data.get("pending_token")
                        print("[通知] 检测到新号待绑定，自动创建新版账号…", flush=True)
                        c = requests.post(sct_base + "/auth/ftj/complete-new", headers=sct_headers,
                                          data={"pending_token": pending_token,
                                                "claim_key": claim_key}, timeout=10)
                        cdata = c.json().get("data") or {}
                        cu = cdata.get("user") or {}
                        status["sendkey"] = cu.get("sendkey")
                        status["nickname"] = cu.get("nickname") or ""
                        break
                    if pstatus == "expired":
                        status["expired"] = True
                        break
                except Exception:
                    pass
                time.sleep(2)
            root.after(0, close_window)

        threading.Thread(target=poll_worker, daemon=True).start()
        root.protocol("WM_DELETE_WINDOW", close_window)
        root.mainloop()

        if status["sendkey"]:
            print(f"[通知] 扫码绑定成功，昵称: {status['nickname']}")
            return status["sendkey"]
        if status["expired"]:
            log("[通知] 二维码已过期，请重新扫码")
        elif not status["closed"]:
            log("[通知] 扫码超时，未获取到 SendKey")
        return None
    except Exception as e:
        log(f"[通知] 扫码流程异常: {e}")
        return None


def cloud_login(phone, pwd):
    """登录单个账号，返回 (session, 错误信息)。成功时错误信息为 None。"""
    s = requests.Session()
    s.keep_alive = False
    try:
        resp = s.post("https://user.allcpp.cn/api/login/normal",
                      data={"account": phone, "password": pwd},
                      headers=login_headers, timeout=10).json()
        if resp.get("token"):
            return s, None
        return s, resp.get("message", resp.get("msg", "登录失败"))
    except Exception as e:
        return s, str(e)

def do_questionnaire(s):
    hq = {"User-Agent": "okhttp/3.14.7", "appHeader": "mobile", "Content-Type": "application/json"}
    try:
        qs = s.get("https://user.allcpp.cn/api/RegisterQuestion/getQuestion?language=0", headers=hq).json()
        if isinstance(qs, list) and qs:
            ans = []
            for q in qs:
                qid = str(q["id"])
                if qid in answer_bank:
                    for opt_id in answer_bank[qid]:
                        ans.append({"optionId": opt_id, "isAnswer": True})
            s.post("https://user.allcpp.cn/api/RegisterQuestion/answer", headers=hq, data=json.dumps(ans))
    except:
        pass

def fetch_prefix():
    global SECRET_PREFIX
    try:
        b64_str = requests.get("http://YOUR-SERVER-HOST/sign_maker.php", timeout=3).text.strip()
        SECRET_PREFIX = base64.b64decode(b64_str).decode()
    except:
        SECRET_PREFIX = ""


# ===================== 代理获取（线程安全） =====================
proxy_fetch_lock = threading.Lock()
proxy_fetch_fail_count = 0
proxy_disabled_until = 0.0
PROXY_MAX_FAIL = 3
PROXY_DISABLE_SEC = 30

def fetch_proxy_threadsafe():
    global proxy_fetch_fail_count, proxy_disabled_until
    if not proxy_manager.is_configured():
        return None, 0.0
    if time.time() < proxy_disabled_until:
        return None, 0.0
    with proxy_fetch_lock:
        if time.time() < proxy_disabled_until:
            return None, 0.0
        proxy = proxy_manager.fetch_proxy()
        if proxy:
            proxy_fetch_fail_count = 0
            return proxy, proxy_manager.proxy_expire_time
        proxy_fetch_fail_count += 1
        if proxy_fetch_fail_count >= PROXY_MAX_FAIL:
            proxy_disabled_until = time.time() + PROXY_DISABLE_SEC
            log(f"[代理] ⚠️ 连续失败{proxy_fetch_fail_count}次，回退直连{PROXY_DISABLE_SEC}秒")
            proxy_fetch_fail_count = 0
        return None, 0.0


# ===================== 抢票结果与工作线程 =====================
class AccountResult:
    def __init__(self, phone):
        self.phone = phone
        self.success = False
        self.already = False
        self.order = ""
        self.message = ""
        self.attempts = 0

def build_params(event_main_id, device_id):
    return {"eventMainId": event_main_id, "ticketMainId": "0", "appVersion": "3.26.6",
            "deviceVersion": "35", "bid": "cn.comicup.apps.cppub", "deviceId": device_id,
            "equipmentType": 1, "deviceSpec": "jiushangchupinbishujingpin"}

def account_worker(ctx, res):
    """单账号下的并发抢票线程；复制 ctx 内会话的登录 cookie，独立代理。"""
    local_session = requests.Session()
    local_session.cookies.update(ctx["session"].cookies)
    local_session.keep_alive = False

    local_proxy = None
    proxy_expire_time = 0.0
    use_proxy = proxy_manager.is_configured()
    local_esa_cnt = 0
    local_crowd_cnt = 0

    ticket_type_id = ctx["ticket_type_id"]
    params = ctx["params"]
    purchaser_ids = ctx["purchaser_ids"]
    count = ctx["count"]

    time.sleep(random.uniform(0, 0.25))
    while not res.success and not res.already:
        # 到售止时间仍未抢到，退出交由上层判 failed
        if ctx.get("sell_end_time") and get_time() >= int(ctx["sell_end_time"]):
            res.message = "已到售止时间"
            return

        if proxy_manager.is_configured() and (local_proxy is None or time.time() >= proxy_expire_time - PROXY_EXPIRE_ADVANCE):
            new_proxy, new_expire = fetch_proxy_threadsafe()
            if new_proxy:
                local_proxy = new_proxy
                local_session.proxies.update(new_proxy)
                proxy_expire_time = new_expire

        with stat_lock:
            global real_attempts
            real_attempts += 1
            res.attempts += 1

        try:
            nonce = "".join(random.choices("abcdefghijklmnopqrstuvwxyz0123456789", k=5))
            timestamp = str(get_time())
            sign = _generate_sign({"timeStamp": timestamp, "nonce": nonce, "ticketTypeId": ticket_type_id})
            res_http = local_session.post("https://www.allcpp.cn/api/ticket/pay/ali.do",
                params=params, headers=headers,
                json={"count": count, "nonce": nonce, "purchaserIds": purchaser_ids,
                      "sign": sign, "ticketTypeId": ticket_type_id, "timeStamp": timestamp},
                timeout=REQUEST_TIMEOUT)
            res_http.close()

            try:
                res_json = res_http.json()
            except:
                res_json = {"raw_text": res_http.text}

            if res_json.get("message") == "相同证件限购一张！":
                res.already = True
                return

            if check_esa_ratelimit(res_http.text, res_http.status_code):
                local_esa_cnt += 1
                tid = threading.get_ident()
                log(f"\n[WARN] ⚠️ ESA限流，{mask_account(res.phone)} 线程{tid} 连续{local_esa_cnt}次，冷却60秒")
                if use_proxy:
                    new_proxy, new_expire = fetch_proxy_threadsafe()
                    if new_proxy:
                        local_proxy = new_proxy
                        local_session.proxies.update(new_proxy)
                        proxy_expire_time = new_expire
                for i in range(60, 0, -1):
                    with print_lock:
                        print(f"\r[WARN] 线程{tid} ESA冷却: {i:2d}秒   ", end="")
                    time.sleep(1)
                with print_lock:
                    print()
                local_crowd_cnt = 0
                continue
            else:
                local_esa_cnt = 0

            if res_json.get("errorCode") == -99999 and res_json.get("message") == "通道拥挤，请稍后再试":
                local_crowd_cnt += 1
                if local_crowd_cnt >= CROWD_THRESHOLD:
                    local_crowd_cnt = 0
                    if proxy_manager.is_configured():
                        new_proxy, new_expire = fetch_proxy_threadsafe()
                        if new_proxy:
                            local_proxy = new_proxy
                            local_session.proxies.update(new_proxy)
                            proxy_expire_time = new_expire
                        else:
                            time.sleep(2)
            else:
                local_crowd_cnt = 0

            if DEBUG_SHOW_RAW:
                log(f"[DEBUG] {mask_account(res.phone)} nonce={nonce} | {json.dumps(res_json, ensure_ascii=False)}")

            if res_json.get("isSuccess"):
                res.success = True
                res.order = res_json.get("result", {}).get("outTradeNo", "未知")
                return
        except Exception as e:
            err_msg = str(e)
            if proxy_manager.is_configured():
                if any(kw in err_msg for kw in ["SOCKS", "Connection", "Proxy", "proxy", "socks", "timeout", "Timeout", "NameResolutionError", "Max retries"]):
                    local_proxy = None
                    proxy_expire_time = 0.0
                    local_session.proxies.clear()
                    new_proxy, new_expire = fetch_proxy_threadsafe()
                    if new_proxy:
                        local_proxy = new_proxy
                        local_session.proxies.update(new_proxy)
                        proxy_expire_time = new_expire
            if DEBUG_SHOW_RAW:
                log(f"[DEBUG] {mask_account(res.phone)} 异常: {err_msg}")
        time.sleep(random.uniform(0.1, 0.15) if use_proxy else random.uniform(0.5, 0.8))


def run_one_account(ctx, client=None, mark_running=False):
    """执行单个账号：等待开售→并发抢票→返回 AccountResult。可选同步 running 状态。"""
    res = AccountResult(ctx["account"])

    if ctx.get("sell_start"):
        while get_time() < int(ctx["sell_start"]):
            print(f"\r等待开售: {(int(ctx['sell_start']) - get_time()) / 1000:.1f} 秒", end="")
            time.sleep(0.2)

    if mark_running and client is not None:
        try:
            client.mark_running(ctx["account"])
        except Exception as e:
            log(f"[状态] 置 running 失败: {e}")

    runners = []
    for _ in range(WORKER_COUNT):
        t = threading.Thread(target=account_worker, args=(ctx, res), daemon=True)
        t.start()
        runners.append(t)

    while True:
        if res.success or res.already:
            break
        if not any(t.is_alive() for t in runners):
            break
        time.sleep(0.2)

    return res


# ===================== 本地单账号模式（不授权分支） =====================
def run_local():
    global auto_login_ok
    print("\n===== 用户登录（本地模式） =====")
    auto_login_ok = False
    acc_info = load_account()

    if acc_info:
        print(f"[INFO] 检测到保存账号：{mask_account(acc_info['phone'])}，尝试自动登录...")
        saved_proxy = acc_info.get("juliang_api_url", "")
        if saved_proxy:
            proxy_manager.set_api_url(saved_proxy)
        try:
            resp = session.post("https://user.allcpp.cn/api/login/normal",
                data={"account": acc_info["phone"], "password": acc_info["pwd"]},
                headers=login_headers, timeout=10).json()
            if resp.get("token"):
                print("[SUCCESS] ✅ 自动登录成功")
                auto_login_ok = True
            else:
                print(f"[ERROR] 自动登录失败: {resp.get('message', resp.get('msg', '未知错误'))}")
                os.remove(ACCOUNT_FILE)
        except Exception as e:
            print(f"[ERROR] 自动登录异常: {e}")
            try: os.remove(ACCOUNT_FILE)
            except: pass

    if not auto_login_ok:
        while True:
            username = input("手机号: ").strip()
            password = input("密码: ").strip()
            if not username or not password:
                print("[ERROR] 账号或密码不能为空")
                continue
            try:
                resp = session.post("https://user.allcpp.cn/api/login/normal",
                    data={"account": username, "password": password},
                    headers=login_headers, timeout=10).json()
                if resp.get("token"):
                    print("[SUCCESS] 登录成功")
                    juliang_input = input("巨量代理API地址（留空则不使用代理）: ").strip()
                    if juliang_input:
                        proxy_manager.set_api_url(juliang_input)
                    save_account(username, password, juliang_input)
                    print("[SUCCESS] 账号和代理配置已保存，下次启动自动登录")
                    break
                else:
                    print(f"[ERROR] 登录失败: {resp.get('message', resp.get('msg', '未知错误'))}")
            except Exception as e:
                print(f"[ERROR] 登录异常: {e}")

    fetch_prefix()
    do_questionnaire(session)

    deviceId = "".join(random.choices("abcdefghijklmnopqrstuvwxyz0123456789", k=32))
    try:
        user_info = session.get("https://user.allcpp.cn/rest/my", headers=headers, timeout=10).json()
        if not user_info.get("id"):
            print(f"[ERROR] 获取用户信息失败: {user_info.get('message', user_info.get('msg', '未知错误'))}")
            os._exit(0)
        print(f"[SUCCESS] 欢迎, {user_info['nickname']} (uid: {user_info['id']})")
    except Exception as e:
        print(f"[ERROR] 获取用户信息异常: {e}")
        os._exit(0)

    if proxy_manager.is_configured():
        print("\n===== 巨量代理初始化 =====")
        if proxy_manager.test_proxy():
            print("[SUCCESS] 巨量代理测试通过")
        else:
            print("[ERROR] 代理测试失败，抢票时自动获取新代理")

    eventMainId = input("活动ID (默认6236): ").strip() or "6236"
    params = build_params(eventMainId, deviceId)
    try:
        ticket_list = session.get("https://www.allcpp.cn/allcpp/ticket/getTicketTypeList.do", params=params, headers=headers).json()
        ticketTypes = ticket_list["ticketTypeList"]
    except Exception as e:
        print(f"[ERROR] 获取票种异常: {e}")
        os._exit(0)
    if not ticketTypes:
        print("[ERROR] 暂无票种")
        os._exit(0)

    print("\n===== 票种列表 =====")
    for i, item in enumerate(ticketTypes, 1):
        print(f"{i}. {item['ticketName']} ￥{item['ticketPrice'] / 100:.2f}")
    while True:
        try:
            choice = int(input(f"选择票种 (1-{len(ticketTypes)}): ").strip()) - 1
            if 0 <= choice < len(ticketTypes):
                break
            print("[ERROR] 超出范围")
        except:
            print("[ERROR] 请输入数字")

    ticketType = ticketTypes[choice]
    ticketTypeId = ticketType["id"]
    ticketName = ticketType["ticketName"]
    sellStartTime = int(ticketType["sellStartTime"])
    sellEndTime = int(ticketType.get("sellEndTime", 0))
    print(f"[INFO] 开售时间: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(sellStartTime / 1000))}")

    try:
        purchaser_list = session.get("https://www.allcpp.cn/allcpp/user/purchaser/getList.do", params=params, headers=headers).json()
        if not isinstance(purchaser_list, list) or not purchaser_list:
            print("[ERROR] 未添加购票人")
            os._exit(0)
    except:
        print("[ERROR] 获取购票人失败")
        os._exit(0)

    print("\n===== 购票人 =====")
    for i, item in enumerate(purchaser_list, 1):
        print(f"{i}. {item['realname']}")
    while True:
        selected = input("选择(逗号分隔): ").strip()
        try:
            select_indices = [int(x)-1 for x in selected.split(",")]
            if all(0 <= i < len(purchaser_list) for i in select_indices):
                break
        except:
            pass
        print("[ERROR] 格式错误")

    purchaserIds = ",".join(str(purchaser_list[i]["id"]) for i in select_indices)
    purchaserNames = ",".join(purchaser_list[i]["realname"] for i in select_indices)
    count = len(select_indices)

    ctx = {"account": acc_info["phone"] if acc_info else username, "session": session,
           "ticket_type_id": ticketTypeId, "params": params, "purchaser_ids": purchaserIds,
           "purchaser_names": purchaserNames, "count": count,
           "sell_start": sellStartTime, "sell_end_time": sellEndTime}

    print("\n" + "="*40)
    print("[SUCCESS] 开始抢票！")
    print("="*40)
    res = run_one_account(ctx)

    if res.success:
        print("\n[SUCCESS] 🎉 抢票成功！")
        print(f"订单号: {res.order}")
    elif res.already:
        print("\n[SUCCESS] 🎉 已检测到该实名证件购票成功！")
    print(f"票种: {ticketName}")
    print(f"购票人: {purchaserNames}")
    print("请尽快完成支付！")

    print("\n请按任意键退出...")
    msvcrt.getch()
    os._exit(0)


# ===================== 分布式授权模式 =====================
def select_ticket_and_purchaser(sess, event_main_id):
    """登录态下拉票种、选票种、拉购票人并选序号；返回 ctx 所需字段。"""
    deviceId = "".join(random.choices("abcdefghijklmnopqrstuvwxyz0123456789", k=32))
    params = build_params(event_main_id, deviceId)

    ticket_list = sess.get("https://www.allcpp.cn/allcpp/ticket/getTicketTypeList.do",
                           params=params, headers=headers, timeout=10).json()
    ticketTypes = ticket_list.get("ticketTypeList", [])
    if not ticketTypes:
        raise RuntimeError("暂无票种")

    print("\n===== 票种列表 =====")
    for i, item in enumerate(ticketTypes, 1):
        print(f"{i}. {item['ticketName']} ￥{item['ticketPrice'] / 100:.2f}")
    while True:
        try:
            choice = int(input(f"选择票种 (1-{len(ticketTypes)}): ").strip()) - 1
            if 0 <= choice < len(ticketTypes):
                break
            print("[ERROR] 超出范围")
        except:
            print("[ERROR] 请输入数字")

    ticketType = ticketTypes[choice]
    ticket_type_id = ticketType["id"]
    ticket_name = ticketType["ticketName"]
    sell_start = int(ticketType["sellStartTime"])
    sell_end = int(ticketType.get("sellEndTime", 0))

    purchaser_list = sess.get("https://www.allcpp.cn/allcpp/user/purchaser/getList.do",
                              params=params, headers=headers, timeout=10).json()
    if not isinstance(purchaser_list, list) or not purchaser_list:
        raise RuntimeError("未添加购票人")

    print("\n===== 购票人 =====")
    for i, item in enumerate(purchaser_list, 1):
        print(f"{i}. {item['realname']}")
    while True:
        selected = input("选择(逗号分隔，如 1,3): ").strip()
        try:
            select_indices = [int(x)-1 for x in selected.split(",")]
            if all(0 <= i < len(purchaser_list) for i in select_indices):
                break
        except:
            pass
        print("[ERROR] 格式错误")

    purchaser_ids_str = ",".join(str(purchaser_list[i]["id"]) for i in select_indices)
    purchaser_names = ",".join(purchaser_list[i]["realname"] for i in select_indices)
    purchaser_indexes = ",".join(str(i + 1) for i in select_indices)

    return {
        "ticket_type_id": ticket_type_id, "ticket_name": ticket_name,
        "sell_start": sell_start, "sell_end": sell_end,
        "params": params,
        "purchaser_ids": purchaser_ids_str, "purchaser_names": purchaser_names,
        "purchaser_indexes": purchaser_indexes, "count": len(select_indices),
    }


def run_distributed():
    global proxy_manager

    if not KEY or not DEVICE_ID:
        log("[ERROR] 未取到激活凭证（KEY/device_id），无法接入账号池，请使用本地模式。")
        os._exit(0)

    node = "node-" + DEVICE_ID[:8]
    print("\n===== 云端分布式账号池 =====")

    client = CloudPoolClient(CORE_API_URL, KEY, DEVICE_ID, node)

    # 本地账号：优先自动登录，失败则手输；登录成功才入池
    acc_info = load_account()
    sess = None
    phone = ""
    pwd = ""
    saved_key = acc_info.get("notify_key", "") if acc_info else ""
    saved_proxy = acc_info.get("juliang_api_url", "") if acc_info else ""

    if acc_info:
        sess, err = cloud_login(acc_info["phone"], acc_info["pwd"])
        if err:
            log(f"[WARN] 本地账号登录失败: {err}")
            sess = None
        else:
            phone, pwd = acc_info["phone"], acc_info["pwd"]
            if saved_proxy:
                proxy_manager.set_api_url(saved_proxy)

    if sess is None:
        while True:
            phone = input("手机号: ").strip()
            pwd = input("密码: ").strip()
            if not phone or not pwd:
                print("[ERROR] 账号或密码不能为空")
                continue
            sess, err = cloud_login(phone, pwd)
            if err is None:
                juliang_input = input("巨量代理API地址（留空则不使用代理）: ").strip()
                if juliang_input:
                    proxy_manager.set_api_url(juliang_input)
                saved_proxy = juliang_input
                break
            print(f"[ERROR] 登录失败: {err}")

    # 自查：该账号此前是否已抢到成功（推送兜底之外的本地提示）
    try:
        q = client.query(phone)
        if q.get("status") == ST_SUCCESS:
            log("[账号] 该账号此前已抢到成功，请到原站点查看订单并支付。")
    except Exception:
        pass

    # 配置抢票成功通知（Server酱扫码绑定；留空走服务端默认通道）
    notify_key = saved_key
    if saved_key:
        print(f"[通知] 已绑定 SendKey: {saved_key[:6]}...{saved_key[-4:]}")
    cfg = input("是否现在扫码绑定/更换通知通道？(y/N): ").strip().lower()
    if cfg in ("y", "yes"):
        scanned = fetch_sendkey_via_qr()
        if scanned:
            notify_key = scanned
        else:
            log("[通知] 未获取到新 SendKey，沿用原通道。")

    fetch_prefix()
    do_questionnaire(sess)

    eventMainId = input("活动ID (默认6236): ").strip() or "6236"
    info = select_ticket_and_purchaser(sess, eventMainId)

    # 入池：本地存一份 + 上传数据库 pending
    save_account(phone, pwd, saved_proxy if proxy_manager.is_configured() else "", notify_key)
    try:
        r = client.add(phone, pwd, eventMainId, info["ticket_type_id"],
                       info["purchaser_indexes"], info["sell_end"], notify_key)
        log(f"[账号池] 入池结果: {json.dumps(r, ensure_ascii=False)}")
    except Exception as e:
        log(f"[账号池] 入池异常: {e}")

    self_ctx = {"account": phone, "session": sess, "ticket_type_id": info["ticket_type_id"],
                "params": info["params"], "purchaser_ids": info["purchaser_ids"],
                "purchaser_names": info["purchaser_names"], "count": info["count"],
                "sell_start": info["sell_start"], "sell_end_time": info["sell_end"]}

    print("\n" + "="*40)
    print("[SUCCESS] 开始抢自己的账号！")
    print("="*40)
    self_res = run_one_account(self_ctx, client=client, mark_running=True)

    if self_res.success or self_res.already:
        log(f"[账号] 🎉 {mask_account(phone)} 抢票成功，订单号: {self_res.order}")
        try: client.report(phone, ST_SUCCESS, order=self_res.order)
        except Exception as e: log(f"[上报] 失败: {e}")
    else:
        log(f"[账号] {mask_account(phone)} 到售止未抢到: {self_res.message}")
        try: client.report(phone, ST_FAILED)
        except Exception as e: log(f"[上报] 失败: {e}")

    # ===== 协助他人账号续抢循环 =====
    while True:
        try:
            data = client.claim(limit=1)
        except Exception as e:
            log(f"[调度] 领取协助账号异常: {e}")
            time.sleep(3)
            continue

        accounts = data.get("accounts", []) or []
        if not accounts:
            log("[调度] 没有未满员的 running 账号，本轮结束。")
            break

        acc = accounts[0]
        a_phone = acc.get("account", "")
        a_pwd = acc.get("pwd", "")
        if not a_phone:
            continue

        log(f"[调度] 接入协助: {mask_account(a_phone)}")
        a_sess, a_err = cloud_login(a_phone, a_pwd)
        if a_err:
            log(f"[账号] {mask_account(a_phone)} 登录失败: {a_err}")
            try: client.report(a_phone, ST_FAILED)
            except Exception as e: log(f"[上报] 失败: {e}")
            try: client.release(a_phone)
            except: pass
            continue

        do_questionnaire(a_sess)

        a_event = acc.get("event_id", eventMainId)
        a_ticket = acc.get("ticket_type_id", "")
        a_purchaser_idx = acc.get("purchaser_ids", "1")
        a_sell_end = acc.get("sell_end_time", 0)

        a_device = "".join(random.choices("abcdefghijklmnopqrstuvwxyz0123456789", k=32))
        a_params = build_params(a_event, a_device)
        try:
            a_purchasers = a_sess.get("https://www.allcpp.cn/allcpp/user/purchaser/getList.do",
                                      params=a_params, headers=headers, timeout=10).json()
        except Exception as e:
            a_purchasers = []
            log(f"[账号] {mask_account(a_phone)} 购票人获取失败: {e}")

        idx_list = parse_indexes(a_purchaser_idx)
        sel = [a_purchasers[i] for i in idx_list if isinstance(a_purchasers, list) and 0 <= i < len(a_purchasers)]
        if not sel and isinstance(a_purchasers, list) and a_purchasers:
            sel = [a_purchasers[0]]
        if not sel:
            try: client.report(a_phone, ST_FAILED)
            except Exception as e: log(f"[上报] 失败: {e}")
            try: client.release(a_phone)
            except: pass
            continue

        a_purchaser_ids = ",".join(str(p["id"]) for p in sel)
        a_purchaser_names = ",".join(p["realname"] for p in sel)

        a_ctx = {"account": a_phone, "session": a_sess, "ticket_type_id": a_ticket,
                 "params": a_params, "purchaser_ids": a_purchaser_ids,
                 "purchaser_names": a_purchaser_names, "count": len(sel),
                 "sell_start": 0, "sell_end_time": a_sell_end}

        a_res = run_one_account(a_ctx)

        if a_res.success or a_res.already:
            log(f"[账号] 🎉 {mask_account(a_phone)} 协助成功，订单号: {a_res.order}")
            try: client.report(a_phone, ST_SUCCESS, order=a_res.order)
            except Exception as e: log(f"[上报] 失败: {e}")
        else:
            log(f"[账号] {mask_account(a_phone)} 协助结束: {a_res.message}")
            try: client.report(a_phone, ST_FAILED)
            except Exception as e: log(f"[上报] 失败: {e}")
        try: client.release(a_phone)
        except Exception as e: log(f"[释放] 失败: {e}")

    print("\n请按任意键退出...")
    msvcrt.getch()
    os._exit(0)


# ===================== 入口 =====================
AUTH_NOTICE = (
    "\n[授权声明] 账号池仅可加入本人持有、或已获得账号主人明确授权的账号；\n"
    "禁止上传他人账号、禁止用于撞库或批量获取账号。选择云端分布式即代表你已取得相应授权。\n"
)

if __name__ == "__main__":
    print(AUTH_NOTICE)
    mode = input("是否启用云端分布式账号池？(y/N): ").strip().lower()
    if mode in ("y", "yes"):
        run_distributed()
    else:
        run_local()
