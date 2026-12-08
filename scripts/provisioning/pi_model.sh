# Which Raspberry Pi this is, and Pi 5 RTC charging. Sourced by tests and
# embedded by setup.sh in its SSH session, so it only defines things.
# control-server/pi_model.py holds the same model rule for the server;
# control-server/tests/test_pi_model.py runs both over one table.

# pi_generation "<contents of /proc/device-tree/model>" prints 3, 4, 5, ...
# and nothing for anything else (a Zero, an original Pi, not a Pi).
pi_generation() {
  local re='^Raspberry Pi (Compute Module )?([2-9])(00[+]?|S)?([[:space:]]|$)'
  if [[ "$1" =~ $re ]]; then
    echo "${BASH_REMATCH[2]}"
  fi
}

# enable_rtc_charging <config.txt> turns on trickle charging of the Pi 5's
# clock battery (3.0 V, the voltage in microvolts), under [pi5] so the card
# behaves as before in another model. Only for the rechargeable ML-2020 cell:
# never turn it on with a CR2032 or a lithium-ion cell in the socket.
enable_rtc_charging() {
  if grep -q '^dtparam=rtc_bbat_vchg=' "$1"; then
    echo "  RTC charging is already set: $(grep '^dtparam=rtc_bbat_vchg=' "$1" | tail -1)"
    return 0
  fi
  printf '\n[pi5]\n# Charge the rechargeable RTC battery (ML-2020)\ndtparam=rtc_bbat_vchg=3000000\n[all]\n' >> "$1"
  echo "  RTC battery charging on from the next boot."
}
