# Copyright 2025-2026 Chris Yang (yangwhale)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Authentication module."""

import logging

log = logging.getLogger("closecrab.core.auth")


def allowlist_permits(allowed, user_id, allow_all: bool = False) -> bool:
    """白名单判定的唯一口径（Discord / 飞书 / 钉钉共用）。

    空白名单＝拒绝所有人（2027-01-01 起，原来是放行所有人）。要对所有人开放，
    必须在 Firestore 配置里显式写 `allow_all: true`。
    """
    if allow_all is True:
        return True
    return bool(allowed) and user_id in allowed


class Auth:
    """用户鉴权，基于白名单。

    Args:
        allowed_user_ids: 允许的用户 ID 集合。空集合表示**拒绝所有用户**。
        allow_all: 显式开放给所有人（对应配置里的 `allow_all: true`）。
        warn_if_empty: 名单为空时是否打「all users will be rejected」警告。这份名单是 Discord 的
            （`allowed_user_ids`），只有 Discord 通道真拿它鉴权；主通道 / 钉钉 / web 用各自的名单，
            对它们打这条是误报，所以 main 只在 Discord 通道传 True。
    """

    def __init__(self, allowed_user_ids: set[int] = None, allow_all: bool = False,
                 warn_if_empty: bool = True):
        self._allowed = allowed_user_ids or set()
        self._allow_all = allow_all is True
        if self._allow_all:
            log.warning("auth: allow_all=true — this bot accepts messages from ANY user")
        elif not self._allowed and warn_if_empty:
            log.warning("auth: allowlist is empty — all users will be rejected "
                        "(set allowed users, or allow_all: true to open it)")

    @property
    def allow_all(self) -> bool:
        return self._allow_all

    def is_allowed(self, user_id: int) -> bool:
        return allowlist_permits(self._allowed, user_id, self._allow_all)