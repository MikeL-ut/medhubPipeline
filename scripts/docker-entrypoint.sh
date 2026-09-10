#!/usr/bin/env bash
set -euo pipefail

needs_kerberos=0
for auth_value in "${MEDHUB_SOURCE_AUTH:-}" "${MEDHUB_TARGET_AUTH:-trusted}"; do
  case "${auth_value,,}" in
    trusted|windows|integrated|active_directory_integrated)
      needs_kerberos=1
      ;;
  esac
done

if [[ -n "${MEDHUB_KRB5_KEYTAB:-}" || -n "${MEDHUB_KRB5_PRINCIPAL:-}" ]]; then
  if [[ -z "${MEDHUB_KRB5_KEYTAB:-}" || -z "${MEDHUB_KRB5_PRINCIPAL:-}" ]]; then
    echo "Both MEDHUB_KRB5_KEYTAB and MEDHUB_KRB5_PRINCIPAL are required for keytab auth." >&2
    exit 1
  fi
  if [[ ! -r "$MEDHUB_KRB5_KEYTAB" ]]; then
    echo "Kerberos keytab is not readable: $MEDHUB_KRB5_KEYTAB" >&2
    exit 1
  fi
  kinit -kt "$MEDHUB_KRB5_KEYTAB" "$MEDHUB_KRB5_PRINCIPAL"
fi

if [[ "$needs_kerberos" == "1" ]]; then
  if ! klist -s; then
    echo "No Kerberos credentials are available for trusted SQL Server authentication." >&2
    echo "Mount a keytab and set MEDHUB_KRB5_KEYTAB/MEDHUB_KRB5_PRINCIPAL, or use SQL auth." >&2
    exit 1
  fi
fi

exec python /app/run_medhub_pipeline.py "$@"
