"""钉钉官方事件订阅签名 helper（批次五十七）。

钉钉事件订阅的 ``msg_signature`` 算法由**官方协议固定**为
``sha1(sorted([token, timestamp, nonce, encrypt]).join(''))``：它只用于回调报文
的完整性/来源校验，不用于密码存储、口令派生或任何需要抗碰撞性的安全用途。
``usedforsecurity=False`` 明确这一语义并满足 Bandit B324。

该 helper 是仓库内唯一的协议强制 SHA-1 用例；``.github/codeql/codeql-config.yml``
只对**这个文件**做 scoped ``paths-ignore``（不全局关闭弱哈希查询），理由见该
配置文件注释。
"""

from __future__ import annotations

import hashlib


def dingtalk_event_signature(token: str, timestamp: str, nonce: str, encrypted: str) -> str:
    """官方事件订阅签名：``sha1(sorted([token,timestamp,nonce,encrypt]).join(''))``。

    排序拼接是钉钉协议规定；参数顺序与调用方无关。返回小写十六进制。
    """
    return hashlib.sha1(
        "".join(sorted([token, timestamp, nonce, encrypted])).encode("utf-8"),
        usedforsecurity=False,
    ).hexdigest()


__all__ = ["dingtalk_event_signature"]
