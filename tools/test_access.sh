#!/bin/bash
# Curl tests for the Mac-only check and driver sign-in (app.py, mac_only).
# Start the server first, then from the project folder:  bash tools/test_access.sh
# It asks for any driver's PIN (not shown, not saved).
# "ngrok" below = sending an X-Forwarded-For header, which is what ngrok adds.
# Uses fake-bus-3. Prints PASS/FAIL per line.

APP=http://localhost:8000
BUS=fake-bus-3
read -r -s -p "A driver's PIN: " PIN; echo
NGROK=(-H "X-Forwarded-For: 1.2.3.4")
fails=0

check() {   # check <expected status> <label> <curl args...>
  local want=$1 label=$2; shift 2
  local got
  got=$(curl -s -o /dev/null -w "%{http_code}" --max-time 3 "$@")
  if [ "$got" = "$want" ]; then echo "PASS  $got  $label"; else echo "FAIL  $got (wanted $want)  $label"; fails=$((fails+1)); fi
}

echo "--- from this Mac (no header): manager works with no PIN; driver data needs a PIN here too"
check 200 "manager page /"            $APP/
check 200 "/buses"                    $APP/buses
check 200 "/roster/no-pin"            $APP/roster/no-pin
check 401 "/driver/$BUS/state"        $APP/driver/$BUS/state
check 401 "/driver/$BUS/events"       $APP/driver/$BUS/events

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
check 401 "/driver/mine"              "${NGROK[@]}" $APP/driver/mine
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
headers=$(curl -s -D - -o /dev/null "${NGROK[@]}" -X POST -H "Content-Type: application/json" -d "{\"pin\":\"$PIN\"}" $APP/driver/login)
echo "$headers" | grep -i "^set-cookie" | sed -E 's/driver_session=[^;]+/driver_session=<token>/'
TOKEN=$(echo "$headers" | grep -i "^set-cookie" | sed -E 's/.*driver_session=([^;]+).*/\1/' | tr -d '\r')
if [ -n "$TOKEN" ]; then echo "PASS  right PIN set a cookie"; else echo "FAIL  right PIN set no cookie"; fails=$((fails+1)); fi
COOKIE=(-H "Cookie: driver_session=$TOKEN")

echo "--- through ngrok, with the cookie: only their own bus"
check 200 "/driver/mine"              "${NGROK[@]}" "${COOKIE[@]}" $APP/driver/mine
check 403 "/driver/buses (no bus list for drivers)" "${NGROK[@]}" "${COOKIE[@]}" $APP/driver/buses
MINE=$(curl -s "${NGROK[@]}" "${COOKIE[@]}" $APP/driver/mine | sed -nE 's/.*"door_id": *"([^"]+)".*/\1/p')
OTHER=$BUS; [ "$MINE" = "$BUS" ] && OTHER=fake-bus-4
check 403 "/driver/$OTHER/state (not their bus)" "${NGROK[@]}" "${COOKIE[@]}" $APP/driver/$OTHER/state
if [ -n "$MINE" ]; then
  check 200 "/driver/$MINE/state (their bus)"  "${NGROK[@]}" "${COOKIE[@]}" $APP/driver/$MINE/state
  check 200 "/driver/$MINE/events (their bus)" "${NGROK[@]}" "${COOKIE[@]}" $APP/driver/$MINE/events
  check 404 "POST /driver/$MINE/route/start (drivers can't start routes)" "${NGROK[@]}" "${COOKIE[@]}" -X POST -d '{}' $APP/driver/$MINE/route/start
else
  echo "SKIP  their own bus: no route running for this driver (tap their card or Start route, then rerun)"
fi
check 200 "/bus.png"                  "${NGROK[@]}" "${COOKIE[@]}" $APP/bus.png
check 404 "/photo/x (allowed; no such photo)" "${NGROK[@]}" "${COOKIE[@]}" $APP/photo/x
check 403 "cookie doesn't open manager /buses" "${NGROK[@]}" "${COOKIE[@]}" $APP/buses

echo "--- PINs never in a response"
leak=0
for url in /driver/mine ${MINE:+/driver/$MINE/state}; do
  curl -s "${NGROK[@]}" "${COOKIE[@]}" $APP$url | grep -q -E "\"pin\"|\"$PIN\"" && { echo "FAIL  PIN in $url"; leak=1; }
done
for url in /buses /routes /students /roster/no-pin /bus/$BUS; do
  curl -s $APP$url | grep -q -E "\"pin\"|\"$PIN\"" && { echo "FAIL  PIN in $url"; leak=1; }
done
[ $leak = 0 ] && echo "PASS  no PIN in any response" || fails=$((fails+1))

echo "--- sign out"
curl -s "${NGROK[@]}" "${COOKIE[@]}" $APP/driver/mine | grep -q '"name": *"[^"]' \
  && echo "PASS  /driver/mine: name = a driver's name" || { echo "FAIL  name missing"; fails=$((fails+1)); }
check 401 "/driver/mine from this Mac, not signed in" $APP/driver/mine
check 200 "POST /driver/logout"       "${NGROK[@]}" "${COOKIE[@]}" -X POST $APP/driver/logout
check 401 "old cookie after sign out" "${NGROK[@]}" "${COOKIE[@]}" $APP/driver/mine

echo
[ $fails = 0 ] && echo "All passed." || echo "$fails failed."
