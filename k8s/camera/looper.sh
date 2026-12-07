#!/bin/bash
# Fake camera video for the looper container (linuxserver/ffmpeg image).
#
# 1. Pre-renders a COLS x ROWS grid of 16:9 views across gouda-heart.jpg, so pan
#    and tilt can move around the picture. Also a black frame for privacy mode.
# 2. Streams whichever view the api names in $STATE/view, re-encoded with the
#    stream settings the api writes to $STATE/encode ("1920x1080 15 2048 VBR").
#    A settings change restarts the encoder, as a real camera does.
# 3. Draws $STATE/osd (settings and PTZ position) and a clock on every frame.
set -u

SRC=${SRC:-/app/gouda-heart.jpg}
STATE=${STATE_DIR:-/state}
VIEWS=${VIEWS_DIR:-/views}
COLS=${VIEW_COLS:-9}
ROWS=${VIEW_ROWS:-19}
RTSP=${RTSP_URL:-rtsp://127.0.0.1:8554/cam/realmonitor}
FONT=${FONT:-/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf}

render_views() {
    local IW IH W H c r x y
    IFS=, read -r IW IH < <(ffprobe -v error -select_streams v:0 \
        -show_entries stream=width,height -of csv=p=0 "$SRC")
    # The camera sees a 16:9 window covering 3/4 of the picture's limiting side.
    W=$(( IW * 3 / 4 )); H=$(( W * 9 / 16 ))
    if [ "$H" -gt "$IH" ]; then H=$(( IH * 3 / 4 )); W=$(( H * 16 / 9 )); fi
    W=$(( W / 2 * 2 )); H=$(( H / 2 * 2 ))
    echo "picture ${IW}x${IH}, view ${W}x${H}, grid ${COLS}x${ROWS}"

    ffmpeg -nostdin -loglevel error -y -f lavfi -i color=black:s=1280x720 \
        -frames:v 1 "$VIEWS/privacy.jpg"
    for (( c = 0; c < COLS; c++ )); do
        for (( r = 0; r < ROWS; r++ )); do
            x=$(( (IW - W) * c / (COLS - 1) ))
            y=$(( (IH - H) * r / (ROWS - 1) ))
            ffmpeg -nostdin -loglevel error -y -i "$SRC" \
                -vf "crop=$W:$H:$x:$y,scale=1280:720" -q:v 3 "$VIEWS/${c}_${r}.jpg"
        done
    done
    echo "rendered $(( COLS * ROWS )) views"
}

# Write the current view as JPEG frames to stdout, $1 frames per second.
feed() {
    local interval view f
    interval=$(printf '0.%03d' $(( 1000 / $1 )))
    while :; do
        view=$(<"$STATE/view")
        f="$VIEWS/$view.jpg"
        [ -f "$f" ] || f="$VIEWS/privacy.jpg"
        cat "$f" || exit 0          # encoder gone (settings change): stop feeding
        sleep "$interval"
    done
}

mkdir -p "$VIEWS"
render_views

until [ -f "$STATE/encode" ] && [ -f "$STATE/view" ] && [ -f "$STATE/osd" ]; do
    echo "waiting for api state files"; sleep 1
done

TEXT="fontfile=$FONT:fontcolor=white:fontsize=h/28:box=1:boxcolor=black@0.55:boxborderw=8"
while :; do
    enc=$(<"$STATE/encode")
    read -r RES FPS BR CTRL <<<"$enc"
    if [ "$CTRL" = "CBR" ]; then
        rate="-b:v ${BR}k -minrate ${BR}k -maxrate ${BR}k -bufsize ${BR}k"
    else
        rate="-b:v ${BR}k -maxrate $(( BR * 2 ))k -bufsize $(( BR * 2 ))k"
    fi
    echo "encoder start: $RES ${FPS}fps ${BR}kbps $CTRL"

    # shellcheck disable=SC2086
    feed "$FPS" | ffmpeg -nostdin -hide_banner -loglevel warning \
        -use_wallclock_as_timestamps 1 -f image2pipe -c:v mjpeg -i - \
        -vf "fps=$FPS,scale=${RES/x/:},drawtext=$TEXT:textfile=$STATE/osd:reload=1:x=16:y=16,drawtext=$TEXT:text='%{localtime}':x=16:y=h-th-16,format=yuv420p" \
        -c:v libx264 -preset ultrafast -tune zerolatency -g $(( FPS * 2 )) $rate \
        -f rtsp -rtsp_transport tcp "$RTSP" &
    pid=$!

    while kill -0 "$pid" 2>/dev/null; do
        sleep 0.5
        if [ "$(<"$STATE/encode")" != "$enc" ]; then
            echo "settings changed, restarting encoder"
            kill "$pid" 2>/dev/null
            break
        fi
    done
    wait "$pid" 2>/dev/null
    sleep 0.5
done
