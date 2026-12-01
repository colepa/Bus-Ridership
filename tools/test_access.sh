#!/bin/bash
# Curl tests for the Mac-only check and driver sign-in (app.py, mac_only).
# Start the server first, then from the project folder:  bash tools/test_access.sh
# "ngrok" below = sending an X-Forwarded-For header, which is what ngrok adds.
# Uses fake-bus-3 and fake driver PIN 3333 (fake_buses.json). Prints PASS/FAIL per line.

APP=http://localhost:8000
BUS=fake-bus-3
NGROK=(-H "X-Forwarded-For: 1.2.3.4")
fails=0

check() {   # check <expected status> <label> <curl args...>
  local want=$1 label=$2; shift 2
  local got
  got=$(curl -s -o /dev/null -w "%{http_code}" --max-time 3 "$@")
  if [ "$got" = "$want" ]; then echo "PASS  $got  $label"; else echo "FAIL  $got (wanted $want)  $label"; fails=$((fails+1)); fi
}

echo "--- from this Mac (no header): everything works, no PIN"
check 200 "manager page /"            $APP/
check 200 "/buses"                    $APP/buses
check 200 "/roster/no-pin"            $APP/roster/no-pin
check 200 "/driver/$BUS/state"        $APP/driver/$BUS/state
check 200 "/driver/$BUS/events"       $APP/driver/$BUS/events

echo "--- through ngrok: manager endpoints refused"
check 403 "manager page /"            "${NGROK[@]}" $APP/
check 403 "/buses"                    "${NGROK[@]}" $APP/buses
check 403 "/bus/$BUS"                 "${NGROK[@]}" $APP/bus/$BUS
check 403 "/students"                 "${NGROK[@]}" $APP/students
check 403 "/routes"                   "${NGROK[@]}" $APP/routes
check 403 "/photos"                   "${NGROK[@]}" $APP/photos
check 403 "/roster/no-pin"            "${NGROK[@]}" $APP/roster/no-pin
check 403 "/clip/stream"              "${NGROK[@]}" "$APP/clip/stream?camera_id=x&at=1"
check 403 "/clip/playlist.m3u8"       "${NGROK[@]}" "$APP/clip/playlist.m3u8?camera_id=x&at=1"
check 403 "/clip"                     "${NGROK[@]}" "$APP/clip?camera_id=x&at=1"
check 403 "POST /roster/refresh"      "${NGROK[@]}" -X POST $APP/roster/refresh
check 403 "POST /bus/$BUS/resolve"    "${NGROK[@]}" -X POST -d '{"key":"x"}' $APP/bus/$BUS/resolve
check 403 "POST /bus/$BUS/route/end"  "${NGROK[@]}" -X POST $APP/bus/$BUS/route/end
check 403 "POST /demo/history"        "${NGROK[@]}" -X POST -d '[]' $APP/demo/history

echo "--- through ngrok: open paths (their own protection)"
check 403 "/webhook, bad signature (its own check, not the Mac-only one)" "${NGROK[@]}" -X POST -d '{}' $APP/webhook
curl -s "${NGROK[@]}" -X POST -d '{}' $APP/webhook; echo "   <- should say bad signature"
check 404 "/mms/nothing.mp4 (reaches the endpoint: 404, not 403)" "${NGROK[@]}" $APP/mms/nothing.mp4
check 200 "/driver (the page itself)"  "${NGROK[@]}" $APP/driver
check 200 "/driver/$BUS (the page)"   "${NGROK[@]}" $APP/driver/$BUS

echo "--- through ngrok, no cookie: driver data needs a sign-in"
check 401 "/driver/buses"             "${NGROK[@]}" $APP/driver/buses
check 401 "/driver/routes"            "${NGROK[@]}" $APP/driver/routes
check 401 "/driver/$BUS/state"        "${NGROK[@]}" $APP/driver/$BUS/state
check 401 "/driver/$BUS/events"       "${NGROK[@]}" $APP/driver/$BUS/events
check 401 "POST /driver/$BUS/override" "${NGROK[@]}" -X POST -d '{}' $APP/driver/$BUS/override
check 401 "/photo/x"                  "${NGROK[@]}" $APP/photo/x
check 401 "/bus.png"                  "${NGROK[@]}" $APP/bus.png
check 401 "made-up cookie"            "${NGROK[@]}" -H "Cookie: driver_session=madeup" $APP/driver/buses

echo "--- sign in"
start=$(date +%s)
check 401 "wrong PIN"                 "${NGROK[@]}" -X POST -H "Content-Type: application/json" -d '{"pin":"0000"}' $APP/driver/login
echo "      wrong PIN took $(( $(date +%s) - start )) s (should be ~1)"
check 401 "empty PIN"                 "${NGROK[@]}" -X POST -H "Content-Type: application/json" -d '{"pin":""}' $APP/driver/login
headers=$(curl -s -D - -o /dev/null "${NGROK[@]}" -X POST -H "Content-Type: application/json" -d '{"pin":"3333"}' $APP/driver/login)
echo "$headers" | grep -i "^set-cookie" | sed -E 's/driver_session=[^;]+/driver_session=<token>/'
TOKEN=$(echo "$headers" | grep -i "^set-cookie" | sed -E 's/.*driver_session=([^;]+).*/\1/' | tr -d '\r')
if [ -n "$TOKEN" ]; then echo "PASS  right PIN set a cookie"; else echo "FAIL  right PIN set no cookie"; fails=$((fails+1)); fi
COOKIE=(-H "Cookie: driver_session=$TOKEN")

echo "--- through ngrok, with the cookie"
check 200 "/driver/buses"             "${NGROK[@]}" "${COOKIE[@]}" $APP/driver/buses
check 200 "/driver/routes"            "${NGROK[@]}" "${COOKIE[@]}" $APP/driver/routes
check 200 "/driver/$BUS/state"        "${NGROK[@]}" "${COOKIE[@]}" $APP/driver/$BUS/state
check 200 "/driver/$BUS/events"       "${NGROK[@]}" "${COOKIE[@]}" $APP/driver/$BUS/events
check 200 "/bus.png"                  "${NGROK[@]}" "${COOKIE[@]}" $APP/bus.png
check 404 "/photo/x (allowed; no such photo)" "${NGROK[@]}" "${COOKIE[@]}" $APP/photo/x
check 403 "cookie doesn't open manager /buses" "${NGROK[@]}" "${COOKIE[@]}" $APP/buses

echo "--- PINs never in a response"
leak=0
for url in /driver/buses /driver/routes /driver/$BUS/state; do
  curl -s "${NGROK[@]}" "${COOKIE[@]}" $APP$url | grep -q -E '"pin"|"3333"|"4444"|"5555"' && { echo "FAIL  PIN in $url"; leak=1; }
done
for url in /buses /routes /students /roster/no-pin /bus/$BUS; do
  curl -s $APP$url | grep -q -E '"pin"|"3333"|"4444"|"5555"' && { echo "FAIL  PIN in $url"; leak=1; }
done
[ $leak = 0 ] && echo "PASS  no PIN in any response" || fails=$((fails+1))

echo "--- sign out"
curl -s "${NGROK[@]}" "${COOKIE[@]}" $APP/driver/buses | grep -q '"signed_in_as": *"Dana Ortiz"' \
  && echo "PASS  bus list: signed_in_as = Dana Ortiz" || { echo "FAIL  signed_in_as missing"; fails=$((fails+1)); }
curl -s $APP/driver/buses | grep -q '"signed_in_as": *null' \
  && echo "PASS  from this Mac: signed_in_as = null (no Sign out button)" || { echo "FAIL  Mac shows signed_in_as"; fails=$((fails+1)); }
check 200 "POST /driver/logout"       "${NGROK[@]}" "${COOKIE[@]}" -X POST $APP/driver/logout
check 401 "old cookie after sign out" "${NGROK[@]}" "${COOKIE[@]}" $APP/driver/buses

echo
[ $fails = 0 ] && echo "All passed." || echo "$fails failed."
