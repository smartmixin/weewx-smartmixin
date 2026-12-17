#!/bin/sh
# Installs the extension into a fresh WeeWX 5.4.0 station with weectl, checks it is in place
# (and, given a version, that it is that version), uninstalls it and checks nothing is left.
# Used by CI on the built zip and, after a release, on the release's download URLs.
#
#     sh tools/check_install.sh <zip file or URL> [X.Y.Z]
#
# It pip-installs WeeWX into the current Python environment and leaves the station in a
# temporary directory: meant for CI containers, use a throwaway venv to run it locally.
set -eu
source="$1"
expected_version="${2:-}"

# A full WeeWX install, as a user would have it.
pip install "weewx==5.4.0"
wx="$(mktemp -d)/wx"
weectl station create "$wx" --no-prompt
# WeeWX logs to syslog (/dev/log), which a container has no daemon for: every log line would
# print a "--- Logging error ---" traceback. Log to the console instead.
printf '\n[Logging]\n    [[root]]\n        handlers = console,\n' >> "$wx/weewx.conf"

weectl extension install "$source" --yes --config "$wx/weewx.conf"
weectl extension list --config "$wx/weewx.conf" | grep -q "^smartmixin"
grep -q "user.smartmixin.SmartMixin" "$wx/weewx.conf"
grep -q "\[\[SmartMixin\]\]" "$wx/weewx.conf"
test -f "$wx/bin/user/smartmixin.py"
if [ -n "$expected_version" ]; then
    grep -q "^VERSION = \"$expected_version\"$" "$wx/bin/user/smartmixin.py" || {
        echo "installed: $(grep '^VERSION = ' "$wx/bin/user/smartmixin.py"), expected $expected_version"
        exit 1
    }
fi

weectl extension uninstall smartmixin --yes --config "$wx/weewx.conf"
if grep -q "SmartMixin" "$wx/weewx.conf"; then echo "not uninstalled"; exit 1; fi
test ! -e "$wx/bin/user/smartmixin.py"
echo "install/uninstall OK: $source"
