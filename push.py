# -*- coding: utf-8 -*-
"""推送通道：企业微信群机器人 / 邮箱 SMTP / Server酱（微信推送）/ PushPlus（微信推送）。

所有通道都从同一个仓库 Secret 读取：WEWORK_WEBHOOK。填什么值就走哪条通道：

- 填 https://qyapi.weixin.qq.com/...   → 企业微信群机器人（原版行为）
- 填 邮箱#授权码（带 @）                → 邮箱推送：用这个邮箱的 SMTP 发给自己
                                          （QQ邮箱 / 163 / 126 / Gmail 等，授权码不是登录密码）
- 填 SCT 开头的 SendKey                 → Server酱（sct.ftqq.com 微信扫码登录获取）
- 填其它一串不是网址的字符               → 当作 PushPlus token（pushplus.plus）

**想同时用多个通道**，就用分号（;）把它们串起来，例如：
    SCT开头的SendKey;你的邮箱#16位授权码
会按顺序每个通道都发一遍，至少一个成功就算推送成功（避免某个通道挂了导致第二天重复推送）。

内容都是 markdown，发之前做长度校验。
"""

import html
import json
import logging
import random
import re
import smtplib
import time
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage

from config import WEWORK_MSG_TYPE, WEWORK_WEBHOOK

MAX_BYTES = 4000        # 企微 markdown 正文上限（4096 字节，留点余量）
MAX_BYTES_TEXT = 2000   # 企微 text 正文上限（2048 字节，比 markdown 小一半）
SERVERCHAN_API = "https://sctapi.ftqq.com/{sendkey}.send"
SERVERCHAN_TITLE_MAX = 32    # Server酱 标题最多 32 个字符
SERVERCHAN_MAX_CHARS = 30000  # Server酱 正文（desp）上限约 32KB
PUSHPLUS_API = "https://www.pushplus.plus/send"
PUSHPLUS_MAX_CHARS = 18000   # PushPlus 内容上限 2 万字，留点余量
SMTP_TIMEOUT = 25
# 常见邮箱的 SMTP 服务器（SSL 465）。没列出的域名按 smtp.<域名> 猜
SMTP_HOSTS = {
    "qq.com": ("smtp.qq.com", 465),
    "foxmail.com": ("smtp.qq.com", 465),
    "163.com": ("smtp.163.com", 465),
    "126.com": ("smtp.126.com", 465),
    "yeah.net": ("smtp.yeah.net", 465),
    "gmail.com": ("smtp.gmail.com", 465),
    "sina.com": ("smtp.sina.com", 465),
    "sohu.com": ("smtp.sohu.com", 465),
}


class PushError(Exception):
    pass


def _post(url, payload, timeout=15):
    """JSON POST（企业微信 / PushPlus 用这个）。"""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:            # 4xx/5xx 的响应体里通常有具体原因
        body = exc.read().decode("utf-8", "replace") or str(exc)
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        return {"errcode": -1, "errmsg": body[:200], "code": -1, "msg": body[:200],
                "message": body[:200]}


def _post_form(url, fields, timeout=15):
    """表单 POST（Server酱 用这个）。"""
    data = urllib.parse.urlencode(fields).encode("utf-8")
    req = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded; charset=utf-8"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace") or str(exc)
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        return {"code": -1, "message": body[:200]}


def _truncate(text, limit=MAX_BYTES):
    """超长时**按行**截断，不是按字节切。

    按字节切很危险：markdown 的 `[标题](https://…)` 被从中间切开之后，
    企业微信那边渲染出来的是一串残破的链接文本。整行丢掉虽然也是损失，
    但至少剩下的每一行都是完整可读的。
    """
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text

    # 尾部的提示行自己也要占字节，先把它的位置留出来。
    # 不预留的话，加完这行总长度就超过 limit 了 —— 这道"最后一公里"的保险
    # 反而成了唯一会突破上限的地方。
    tail = "…（内容过长，其余已截断）"
    avail = limit - len(tail.encode("utf-8")) - 1     # -1 是提示行前面的那个换行

    kept, used = [], 0
    for line in text.split("\n"):
        size = len(line.encode("utf-8")) + 1     # +1 是这一行的换行符
        if used + size > avail:
            break
        kept.append(line)
        used += size
    if not kept:
        # 极端情况：第一行自己就超长（比如一条超长 URL），退回硬切
        return raw[:limit].decode("utf-8", "ignore")
    kept.append(tail)
    return "\n".join(kept)


def _parse_targets():
    """把 WEWORK_WEBHOOK 解析成推送目标列表。

    可以用分号（中英文都行）、逗号、空格或换行把多个通道串在一起。每一项单独识别：
    - http(s):// 开头 → ("wework", 地址)
    - 带 @（邮箱#授权码）→ ("email", 原值)
    - SCT 开头 → ("serverchan", SendKey)
    - 其它 → ("pushplus", token)
    没配置时返回空列表。
    """
    wh = (WEWORK_WEBHOOK or "").strip()
    if not wh:
        return []
    targets = []
    for item in re.split(r"[\s;；,，]+", wh):
        item = item.strip()
        if not item:
            continue
        if item.lower().startswith("http"):
            targets.append(("wework", item))
        elif "@" in item:
            targets.append(("email", item))
        elif item.upper().startswith("SCT"):
            targets.append(("serverchan", item))
        else:
            targets.append(("pushplus", item))
    return targets


EMAIL_SINGLE_BUDGET = 100000  # 邮箱没有企微 4096 字节的限制：24 条全放进一封也就 ~6KB


def message_budget():
    """单条消息的字节预算。

    只配了邮箱通道时，一封邮件就能装下整份清单，返回一个大值让 build_messages 不再拆页；
    配了企业微信 / Server酱 / PushPlus 时返回 None，调用方继续用 config.MSG_BUDGET
    （3400，给企微 4096 字节上限留余量）。
    """
    targets = _parse_targets()
    if targets and all(channel == "email" for channel, _ in targets):
        return EMAIL_SINGLE_BUDGET
    return None


def _first_line_title(content):
    """拿正文第一行（去掉 markdown 的 **）当消息标题。"""
    first = content.split("\n", 1)[0].strip().strip("*").strip()
    return first or "每日时政"


def _md_to_html(content):
    """把推送用的 markdown 粗略转成 HTML（只处理我们实际用到的 **加粗** 和 [标题](链接)）。"""
    text = html.escape(content)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)",
                  r'<a href="\2">\1</a>', text)
    return ('<div style="font-size:15px;line-height:1.8;'
            'word-break:break-word">' + text.replace("\n", "<br>") + "</div>")


def _smtp_push(addr, auth, content):
    """邮箱推送：用发件邮箱自己的 SMTP 发给它自己。成功返回 True。"""
    domain = addr.rsplit("@", 1)[-1].lower()
    host, port = SMTP_HOSTS.get(domain, ("smtp." + domain, 465))
    subject = _first_line_title(content)[:80]

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = addr
    msg["To"] = addr
    msg.set_content(content)
    msg.add_alternative(_md_to_html(content), subtype="html")

    for attempt in range(3):
        try:
            with smtplib.SMTP_SSL(host, port, timeout=SMTP_TIMEOUT) as s:
                s.login(addr, auth)
                s.send_message(msg)
            logging.info("邮箱推送成功：%s -> %s", host, addr)
            return True
        except Exception as exc:
            logging.error("邮箱推送异常（第 %d 次）：%s", attempt + 1, exc)
            if attempt < 2:
                time.sleep(random.randint(5, 15))
    return False


def _serverchan_push(sendkey, content):
    """Server酱 微信推送：POST https://sctapi.ftqq.com/<SendKey>.send，成功看 code==0。"""
    if len(content) > SERVERCHAN_MAX_CHARS:
        content = content[:SERVERCHAN_MAX_CHARS] + "\n…（内容过长，其余已截断）"

    url = SERVERCHAN_API.format(sendkey=sendkey)
    fields = {
        "title": _first_line_title(content)[:SERVERCHAN_TITLE_MAX],
        "desp": content,
    }
    for attempt in range(3):
        try:
            res = _post_form(url, fields)
            code = res.get("code", -1)
            if code == 0:
                pushid = (res.get("data") or {}).get("pushid", "")
                logging.info("Server酱 推送成功（pushid %s）。", pushid)
                return True
            logging.error("Server酱 返回错误：code=%s message=%s", code, res.get("message"))
            if code == -1 and attempt < 2:      # 网络/服务端异常，过一会儿重试
                time.sleep(random.randint(5, 15))
                continue
            return False
        except Exception as exc:
            logging.error("Server酱 推送异常（第 %d 次）：%s", attempt + 1, exc)
            if attempt < 2:
                time.sleep(random.randint(5, 15))
    return False


def _pushplus_push(token, content):
    """PushPlus 微信推送：POST /send，template=markdown。成功看 code==200。"""
    if len(content) > PUSHPLUS_MAX_CHARS:
        content = content[:PUSHPLUS_MAX_CHARS] + "\n…（内容过长，其余已截断）"

    payload = {
        "token": token,
        "title": _first_line_title(content)[:60],
        "content": content,
        "template": "markdown",
    }
    for attempt in range(3):
        try:
            res = _post(PUSHPLUS_API, payload)
            code = res.get("code", -1)
            if code == 200:
                logging.info("PushPlus 推送成功（流水号 %s）。", res.get("data"))
                return True
            logging.error("PushPlus 返回错误：code=%s msg=%s data=%s",
                          code, res.get("msg"), str(res.get("data"))[:200])
            # 900=请求过于频繁被限流、-1=网络/服务端异常：过一会儿重试
            if code in (900, -1) and attempt < 2:
                time.sleep(random.randint(5, 15))
                continue
            return False
        except Exception as exc:
            logging.error("PushPlus 推送异常（第 %d 次）：%s", attempt + 1, exc)
            if attempt < 2:
                time.sleep(random.randint(5, 15))
    return False


def _wework_push(webhook, content, is_success=True, msg_type=None):
    """企业微信群机器人通道（原版行为）。成功返回 True。"""
    msg_type = (msg_type or WEWORK_MSG_TYPE or "markdown").lower()

    flag = "✅" if is_success else "❌"
    if msg_type == "text":
        # ⚠️ text 类型的上限是 2048 字节，比 markdown 的 4096 小一半。
        #    以前两种情况共用 4000，切成 text 之后长消息会被企微直接拒掉。
        content = _truncate(f"{flag} {content}", MAX_BYTES_TEXT)
        payload = {"msgtype": "text", "text": {"content": content}}
    else:
        content = _truncate(content, MAX_BYTES)
        payload = {"msgtype": "markdown", "markdown": {"content": content}}

    for attempt in range(3):
        try:
            res = _post(webhook, payload)
            errcode = res.get("errcode", -1)
            if errcode == 0:
                logging.info("企业微信推送成功。")
                return True
            # 45009: 接口调用超过限制
            logging.error("企业微信返回错误：errcode=%s errmsg=%s", errcode, res.get("errmsg"))
            if errcode in (45009, -1) and attempt < 2:
                time.sleep(random.randint(5, 15))
                continue
            return False
        except Exception as exc:
            logging.error("企业微信推送异常（第 %d 次）：%s", attempt + 1, exc)
            if attempt < 2:
                time.sleep(random.randint(5, 15))
    return False


CHANNEL_NAMES = {"wework": "企业微信", "email": "邮箱", "serverchan": "Server酱", "pushplus": "PushPlus"}


def push(content, is_success=True, webhook=None, msg_type=None):
    """推送一条消息，返回是否成功。推送失败不抛异常，交由调用方决定怎么处理。

    WEWORK_WEBHOOK 里写了多个通道（分号隔开）时，逐个都发一遍；
    只要**至少一个**通道成功就返回 True，避免一个通道出问题导致第二天重复推送。
    """
    if webhook:                       # 显式传入 webhook 时按原版走企业微信
        targets = [("wework", webhook.strip())]
    else:
        targets = _parse_targets()
    if not targets:
        logging.warning("没配 WEWORK_WEBHOOK，跳过推送。")
        return False

    results = []
    for channel, key in targets:
        if channel == "email":
            addr, _, auth = key.partition("#")
            addr, auth = addr.strip(), auth.strip()
            if not addr or not auth:
                logging.error("邮箱配置格式不对：应为 邮箱地址#SMTP授权码")
                ok = False
            else:
                ok = _smtp_push(addr, auth, content)
        elif channel == "serverchan":
            ok = _serverchan_push(key, content)
        elif channel == "pushplus":
            ok = _pushplus_push(key, content)
        else:
            ok = _wework_push(key, content, is_success=is_success, msg_type=msg_type)
        results.append((channel, bool(ok)))

    if len(results) == 1:
        return results[0][1]

    for channel, ok in results:
        logging.info("多通道推送 · %s：%s", CHANNEL_NAMES.get(channel, channel), "成功" if ok else "失败")
    ok_n = sum(1 for _, ok in results if ok)
    logging.info("多通道推送汇总：%d/%d 个通道成功。", ok_n, len(results))
    return ok_n > 0


def safe_push(content, is_success=True):
    """推送包装：推送自己挂了也不能影响主流程。"""
    try:
        return push(content, is_success=is_success)
    except Exception as exc:
        logging.error("推送过程出错（已忽略）：%s", exc)
        return False