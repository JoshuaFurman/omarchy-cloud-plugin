#!/bin/bash
#
# Interactive drivers for rclone's JSON configuration protocol.
#
# `rclone config create` normally answers backend questions with their
# defaults. iCloud's 2FA question has no default, OneDrive's drive picker often
# defaults to an internal metadata drive or an arbitrary SharePoint library,
# and Google Drive skips the Shared Drive (Team Drive) question unless driven
# interactively. These drivers present the questions that matter and route
# secret-bearing operations through omarchy-cloud-rclone-rc.py over a private
# Unix socket so credentials never appear in process arguments.
#
# Sourced by commands that have already loaded omarchy-cloud-ui.sh.

_CLOUD_RCLONE_RC="${BIN_DIR:-$(dirname "$(realpath "${BASH_SOURCE[0]}")")}/omarchy-cloud-rclone-rc.py"
_CLOUD_MAX_CONFIG_STEPS=40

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

# Presents a drive-list question on stdin and prints the chosen drive id.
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

_cloud_rc_continue() {
  local remote_name="$1" state="$2" answer="$3"
  printf 'opt-bool:nonInteractive=true\0opt-bool:continue=true\0opt:state=%s\0opt:result=%s\0' \
    "$state" "$answer" | python3 "$_CLOUD_RCLONE_RC" --kv update "$remote_name"
}

_run_icloud_loop() {
  local remote_name="$1" response="$2"
  local step=0

  while ((step < _CLOUD_MAX_CONFIG_STEPS)); do
    step=$((step + 1))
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

    local rc_status=0
    response="$(_cloud_rc_continue "$remote_name" "$state" "$answer")" || rc_status=$?
    unset answer
    ((rc_status == 0)) || return "$rc_status"
  done

  bad "rclone authentication exceeded the maximum number of steps."
  return 1
}

# Usage: run_icloud_config_create REMOTE_NAME APPLE_ID APPLE_PASSWORD
# Sends credentials over a private Unix socket so neither the clear nor obscured
# password ever appears in process arguments.
run_icloud_config_create() {
  local remote_name="$1" apple_id="$2" apple_password="$3"
  local response rc_status=0
  response="$(
    printf 'param:service=drive\0param:apple_id=%s\0param:password=%s\0opt-bool:obscure=true\0opt-bool:nonInteractive=true\0' \
      "$apple_id" "$apple_password" |
      python3 "$_CLOUD_RCLONE_RC" --kv create "$remote_name" iclouddrive
  )" || rc_status=$?
  unset apple_password
  ((rc_status == 0)) || return "$rc_status"
  _run_icloud_loop "$remote_name" "$response"
}

# Usage: run_icloud_config_update REMOTE_NAME
run_icloud_config_update() {
  local remote_name="$1"
  local response rc_status=0
  response="$(
    printf 'opt-bool:nonInteractive=true\0' |
      python3 "$_CLOUD_RCLONE_RC" --kv update "$remote_name"
  )" || rc_status=$?
  ((rc_status == 0)) || return "$rc_status"
  _run_icloud_loop "$remote_name" "$response"
}

# Usage: run_gdrive_config REMOTE_NAME SCOPE [CLIENT_ID CLIENT_SECRET]
#
# Drives Google Drive setup through rclone's JSON protocol over a private Unix
# socket so client_secret never appears in process arguments, and asks whether
# to connect My Drive or a Shared Drive (Team Drive).
run_gdrive_config() {
  local remote_name="$1" scope="$2" client_id="${3:-}" client_secret="${4:-}"
  local response rc_status=0
  response="$(
    {
      printf 'param:scope=%s\0' "$scope"
      if [[ -n "$client_id" && -n "$client_secret" ]]; then
        printf 'param:client_id=%s\0param:client_secret=%s\0' "$client_id" "$client_secret"
      fi
      printf 'opt-bool:nonInteractive=true\0'
    } | python3 "$_CLOUD_RCLONE_RC" --kv create "$remote_name" drive
  )" || rc_status=$?
  unset client_secret
  ((rc_status == 0)) || return "$rc_status"

  local step=0
  while ((step < _CLOUD_MAX_CONFIG_STEPS)); do
    step=$((step + 1))
    local state error option_name
    if ! state="$(_cloud_json_field State <<<"$response" 2>/dev/null)"; then
      bad "rclone returned an unreadable Google Drive configuration response."
      return 1
    fi
    error="$(_cloud_json_field Error <<<"$response")"
    [[ -n "$error" ]] && bad "$error"

    if [[ -z "$state" ]]; then
      [[ -z "$error" ]]
      return
    fi

    option_name="$(_cloud_json_option_field Name <<<"$response")"

    local answer=""
    case "$option_name" in
      "")
        answer=""
        ;;
      config_shared_client_id)
        # The wizard already explained the shared-credentials trade-off and
        # confirmed the user's choice before starting rclone.
        answer="true"
        ;;
      config_is_local)
        answer="true"
        ;;
      config_change_team_drive)
        heading "My Drive or a Shared Drive?"
        echo "Choose My Drive for your personal files, or a Shared Drive (Team Drive)"
        echo "to mount a shared workspace drive."
        echo
        local drive_kind
        drive_kind="$(printf '%s\n' \
          "My Drive" \
          "A Shared Drive (Team Drive)" |
          gum choose --header "")" || return 130
        if [[ "$drive_kind" == "A Shared Drive"* ]]; then
          answer="true"
        else
          answer="false"
        fi
        ;;
      config_team_drive)
        heading "Which Shared Drive?"
        echo
        local choose_status=0
        answer="$(choose_drive <<<"$response")" || choose_status=$?
        if ((choose_status == 130)); then
          return 130
        elif ((choose_status != 0)); then
          warn "No Shared Drives were found on this account. Connecting My Drive instead."
          answer=""
        fi
        ;;
      *)
        answer="$(_cloud_json_option_field DefaultStr <<<"$response")"
        ;;
    esac

    rc_status=0
    response="$(_cloud_rc_continue "$remote_name" "$state" "$answer")" || rc_status=$?
    ((rc_status == 0)) || return "$rc_status"
  done

  bad "rclone configuration exceeded the maximum number of steps."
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

  local step=0
  while ((step < _CLOUD_MAX_CONFIG_STEPS)); do
    step=$((step + 1))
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

  bad "rclone configuration exceeded the maximum number of steps."
  return 1
}
