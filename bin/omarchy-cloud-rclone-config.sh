#!/bin/bash
#
# Interactive driver for rclone's JSON configuration protocol.
#
# `rclone config create` normally answers backend questions with their
# defaults. iCloud's 2FA question has no default, so rclone submits a blank code
# immediately instead of waiting for the user. OneDrive's drive picker has a
# default that is frequently the wrong drive, so accepting it silently connects
# the wrong thing. These drivers explicitly present the questions that matter
# and continue the saved authentication state with the answer.
#
# Sourced by commands that have already loaded omarchy-cloud-ui.sh.

_cloud_json_field() {
  python3 -c '
import json, sys
value = json.load(sys.stdin).get(sys.argv[1], "")
if value is None:
    value = ""
print(str(value).lower() if isinstance(value, bool) else value)
' "$1"
}

_cloud_json_option_field() {
  python3 -c '
import json, sys
option = json.load(sys.stdin).get("Option") or {}
value = option.get(sys.argv[1], "")
if value is None:
    value = ""
print(str(value).lower() if isinstance(value, bool) else value)
' "$1"
}

_cloud_json_option_examples() {
  python3 -c '
import json, sys
option = json.load(sys.stdin).get("Option") or {}
for example in option.get("Examples") or []:
    value = str(example.get("Value", ""))
    help_text = str(example.get("Help", "")).replace("\n", " ")
    label = f"{help_text} ({value})" if help_text and help_text != value else value
    print(f"{value}\t{label}")
'
}

# Usage: run_icloud_config REMOTE_NAME <rclone config create/update arguments>
run_icloud_config() {
  local remote_name="$1"
  shift

  local response
  response="$(rclone "$@" --non-interactive)" || return 1

  while true; do
    local state error option_name help_text required is_password exclusive
    if ! state="$(_cloud_json_field State <<<"$response" 2>/dev/null)"; then
      bad "rclone returned an unreadable iCloud authentication response."
      return 1
    fi
    error="$(_cloud_json_field Error <<<"$response")"
    [[ -n "$error" ]] && bad "$error"

    if [[ -z "$state" ]]; then
      [[ -z "$error" ]]
      return
    fi

    option_name="$(_cloud_json_option_field Name <<<"$response")"
    help_text="$(_cloud_json_option_field Help <<<"$response")"
    required="$(_cloud_json_option_field Required <<<"$response")"
    is_password="$(_cloud_json_option_field IsPassword <<<"$response")"
    exclusive="$(_cloud_json_option_field Exclusive <<<"$response")"
    if [[ -z "$option_name" ]]; then
      bad "rclone did not provide the next iCloud authentication question."
      return 1
    fi

    echo "$help_text"
    echo

    local answer=""
    if [[ "$exclusive" == "true" ]]; then
      local -a values=() labels=()
      local value label
      while IFS=$'\t' read -r value label; do
        values+=("$value")
        labels+=("$label")
      done < <(_cloud_json_option_examples <<<"$response")
      ((${#labels[@]} > 0)) || return 1

      local choice
      choice="$(printf '%s\n' "${labels[@]}" | gum choose --header "")" ||
        return 130
      local i
      for i in "${!labels[@]}"; do
        if [[ "${labels[$i]}" == "$choice" ]]; then
          answer="${values[$i]}"
          break
        fi
      done
    else
      local placeholder="$option_name"
      case "$option_name" in
        config_2fa)     placeholder="6-digit code or sms" ;;
        config_2fa_sms) placeholder="SMS verification code" ;;
      esac

      local -a input_args=(input --placeholder "$placeholder")
      [[ "$is_password" == "true" ]] && input_args+=(--password)
      while true; do
        answer="$(gum "${input_args[@]}")" || return 130
        [[ "$required" != "true" || -n "$answer" ]] && break
        bad "A response is required."
      done
    fi

    # The first step persisted the credentials, cookies and private auth
    # session. Continue against that remote so no password appears here.
    response="$(rclone config update "$remote_name" \
      --continue --state "$state" --result "$answer" --non-interactive)" ||
      return 1
  done
}

# Drive names, one per line as "value<TAB>label". The label is the drive's
# human name alone -- OneDrive drive ids run to seventy characters and wrap
# the menu into unreadability. Two drives with the same name get the id
# appended so the menu never shows identical rows that mean different things.
_cloud_json_drive_choices() {
  python3 -c '
import json, sys
option = json.load(sys.stdin).get("Option") or {}
examples = option.get("Examples") or []
names = [str(e.get("Help", "")).replace("\n", " ").strip() or str(e.get("Value", ""))
         for e in examples]
for example, name in zip(examples, names):
    value = str(example.get("Value", ""))
    label = f"{name} ({value})" if names.count(name) > 1 else name
    print(f"{value}\t{label}")
'
}

# Presents the config_driveid question on stdin and prints the chosen drive id.
# Returns 1 when rclone offered no drives, 130 when the user cancelled.
choose_drive() {
  local -a values=() labels=()
  local value label
  while IFS=$'\t' read -r value label; do
    values+=("$value")
    labels+=("$label")
  done < <(_cloud_json_drive_choices)
  ((${#values[@]} > 0)) || return 1

  # One drive is no decision; don't stop the wizard to ask.
  if ((${#values[@]} == 1)); then
    printf '%s\n' "${values[0]}"
    return 0
  fi

  local choice
  choice="$(printf '%s\n' "${labels[@]}" | gum choose --header "")" || return 130
  local i
  for i in "${!labels[@]}"; do
    if [[ "${labels[$i]}" == "$choice" ]]; then
      printf '%s\n' "${values[$i]}"
      return 0
    fi
  done
  return 1
}

# Usage: run_drive_picker_config REMOTE_NAME <rclone config create arguments>
#
# Drives `rclone config create` through the JSON protocol, answering every
# question with rclone's default except the post-sign-in drive picker. rclone's
# default there is the first drive Microsoft returns, which is frequently not
# the user's OneDrive: modern personal accounts list internal bookkeeping
# drives (ODCMetadataArchive and friends) first, which reject every query with
# "ObjectHandle is Invalid", and business tenants list every SharePoint library
# the user can reach, in no guaranteed order. Which drive is theirs is the one
# question only the user can answer.
run_drive_picker_config() {
  local remote_name="$1"
  shift

  local response
  response="$(rclone "$@" --non-interactive)" || return 1

  while true; do
    local state error option_name
    if ! state="$(_cloud_json_field State <<<"$response" 2>/dev/null)"; then
      bad "rclone returned an unreadable configuration response."
      return 1
    fi
    error="$(_cloud_json_field Error <<<"$response")"
    # A failed drive probe ("ObjectHandle is Invalid") lands here with the
    # picker re-presented on the next loop, so showing the error and carrying
    # on gives the user another pick rather than a dead wizard.
    [[ -n "$error" ]] && bad "$error"

    if [[ -z "$state" ]]; then
      [[ -z "$error" ]]
      return
    fi

    # A state with no question means "carry on": rclone lands here after a
    # failed drive probe, and continuing with an empty answer re-enters the
    # flow at the connection-type question, leading back to the picker.
    option_name="$(_cloud_json_option_field Name <<<"$response")"

    local answer
    case "$option_name" in
      "")
        answer=""
        ;;
      config_driveid)
        heading "Which drive holds your files?"
        echo "Microsoft lists internal bookkeeping drives (and on work accounts,"
        echo "every SharePoint library you can reach) alongside your own files."
        echo "Your own files live on the drive named OneDrive."
        echo
        local choose_status=0
        answer="$(choose_drive <<<"$response")" || choose_status=$?
        if ((choose_status == 130)); then
          return 130
        elif ((choose_status != 0)); then
          bad "rclone did not offer any drives to choose from."
          return 1
        fi
        ;;
      *)
        # rclone's defaults are right for everything else: sign in with the
        # local browser, connection type "onedrive", accept the probed drive.
        # The browser question blocks inside the next rclone call while the
        # user signs in, exactly as the plain create did.
        answer="$(_cloud_json_option_field DefaultStr <<<"$response")"
        ;;
    esac

    response="$(rclone config update "$remote_name" \
      --continue --state "$state" --result "$answer" --non-interactive)" ||
      return 1
  done
}
