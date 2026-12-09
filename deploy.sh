#!/bin/sh
# Build the Voice Search IPK, install it on the TV over SSH, give the service root
# and start it (it installs the daemon, the plugin manifest and the boot hook).
# Usage: ./deploy.sh [ssh-host]   (default: lgtv)
set -e
HOST=${1:-lgtv}
cd "$(dirname "$0")"
OUT=$(node build.mjs | tail -1 | sed 's/  (.*//')
IPK=$(basename "$OUT")
echo "Installing $IPK on $HOST"
ssh -o BatchMode=yes "$HOST" "cat > /tmp/$IPK" < "$OUT"
# Note: no pkill -f with a pattern that also appears in this command line,
# or the remote shell kills itself.
ssh -o BatchMode=yes "$HOST" "
  A=/media/developer/apps/usr/palm/applications/io.github.arcataroger.voicesearch/appinfo.json
  before=\$(stat -c %Y \$A 2>/dev/null || echo 0)
  luna-send -n 1 luna://com.webos.appInstallService/dev/install '{\"id\":\"io.github.arcataroger.voicesearch\",\"ipkUrl\":\"/tmp/$IPK\",\"subscribe\":false}' </dev/null >/dev/null
  i=0
  while [ \$i -lt 60 ]; do
    now=\$(stat -c %Y \$A 2>/dev/null || echo 0)
    [ \"\$now\" != \"\$before\" ] && [ \"\$now\" != 0 ] && break
    sleep 1; i=\$((i+1))
  done
  [ \$i -lt 60 ] && echo installed || { echo 'install timed out'; exit 1; }
  sleep 3
  rm -f /tmp/$IPK
  /media/developer/apps/usr/palm/services/org.webosbrew.hbchannel.service/elevate-service io.github.arcataroger.voicesearch.service >/dev/null 2>&1 && echo 'service elevated'
  pkill -f '^io\\.github\\.arcataroger\\.voicesearch\\.service' || true
  sleep 1
  luna-send -n 1 -w 15000 luna://io.github.arcataroger.voicesearch.service/status '{}' </dev/null | sed 's/^/status: /'
" 2>&1 | grep -v -E 'post-quantum|store now|openssh.com'
