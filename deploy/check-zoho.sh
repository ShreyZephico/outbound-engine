#!/usr/bin/env bash
# Can this server reach Zoho? The engine talks to Zoho Mail over HTTPS (REST API + OAuth), so 443 to the
# India data centre is what matters. SMTP/IMAP ports are checked too, for information only.
set -euo pipefail

fail=0
check() {  # host port label required(1/0)
  if nc -z -w 5 "$1" "$2" >/dev/null 2>&1; then
    printf 'PASS  %-22s %s:%s\n' "$3" "$1" "$2"
  elif [ "$4" = 1 ]; then
    printf 'FAIL  %-22s %s:%s\n' "$3" "$1" "$2"; fail=1
  else
    printf 'info  %-22s %s:%s not reachable (not used by the engine)\n' "$3" "$1" "$2"
  fi
}

check accounts.zoho.in 443 "Zoho OAuth (needed)" 1
check mail.zoho.in     443 "Zoho Mail API (needed)" 1
check smtppro.zoho.in  465 "SMTP SSL" 0
check smtppro.zoho.in  587 "SMTP STARTTLS" 0
check imappro.zoho.in  993 "IMAP SSL" 0

# and an actual HTTPS answer, not just an open port
if code=$(curl -s -o /dev/null -m 10 -w '%{http_code}' https://mail.zoho.in/api/accounts); [ "$code" != "000" ]; then
  printf 'PASS  %-22s HTTPS answered (%s; 401 without a token is expected)\n' "Zoho Mail API" "$code"
else
  printf 'FAIL  %-22s no HTTPS answer from mail.zoho.in\n' "Zoho Mail API"; fail=1
fi

if [ "$fail" -eq 0 ]; then
  echo "All required checks passed."
else
  echo "Some required checks FAILED."
  exit 1
fi
