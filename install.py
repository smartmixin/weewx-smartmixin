#
#    Copyright (c) 2026 SmartMixin
#
#    This program is free software: you can redistribute it and/or modify it under the terms
#    of the GNU General Public License as published by the Free Software Foundation, version 3.
#    See the file LICENSE for your full rights.
#
"""Installer for weewx-smartmixin.

    weectl extension install weewx-smartmixin-X.Y.Z.zip     (WeeWX 5)
    wee_extension --install weewx-smartmixin-X.Y.Z.zip      (WeeWX 4, best effort)

Then set `key` in [StdRESTful] [[SmartMixin]] and restart WeeWX. Reinstalling keeps your key;
uninstalling removes the whole [[SmartMixin]] section, key included.
"""

from io import StringIO

import configobj
from weecfg.extension import ExtensionInstaller

VERSION = "0.3.0"

CONFIG = """
[StdRESTful]
    [[SmartMixin]]
        # The upload key of your SmartMixin station, shown in the SmartMixin app.
        # Optional: archive fields that are never sent, for example
        #   exclude_fields = lightning_distance
        # Optional: at first start, the history of your archive is sent, up to
        # backfill_days back (1 to 3650, default 365). To send no history at all, use
        # backfill = false.
        # backfill_days = 365
        # backfill = false
        key = replace_me
"""


def loader():
    return SmartMixinInstaller()


class SmartMixinInstaller(ExtensionInstaller):
    def __init__(self):
        super().__init__(
            version=VERSION,
            name="smartmixin",
            description="Uploads WeeWX archive records to a SmartMixin push station.",
            author="SmartMixin",
            author_email="contact@smartmixin.io",
            restful_services="user.smartmixin.SmartMixin",
            config=configobj.ConfigObj(StringIO(CONFIG)),
            files=[("bin/user", ["bin/user/smartmixin.py"])],
        )
