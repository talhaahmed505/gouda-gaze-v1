# Gouda Gaze on Kubernetes

Gouda Gaze runs unchanged as one pod on worker1, against a fake camera on worker2.
Monitoring (phases 3-6) will live in `talha-monitoring`.

| Node | IP | Runs |
|---|---|---|
| k8s-c2213-master | 44.41.5.100 | control plane; `kubectl` and `helm` are run here |
| k8s-c2213-worker1 | 44.41.5.110 | `gouda-gaze` pod (app + go2rtc), host network, local volume |
| k8s-c2213-worker2 | 44.41.5.120 | `fake-camera` pod (api + mediamtx + looper) |

| Namespace | Contents |
|---|---|
| `talha-gouda` | app pod, ConfigMaps, Secret, PVC |
| `talha-camera` | fake camera |
| `talha-monitoring` | observability stack (later phases) |

## Files

```
00-namespaces.yaml        the three namespaces with pod-security labels
camera/mock_camera.py     fake Amcrest HTTP API (stdlib Python)
camera/looper.sh          fake camera video: PTZ view grid, encoder with the saved stream settings
camera/gouda-heart.jpg    picture the fake camera streams and returns as snapshots
camera/fake-camera.yaml   fake camera Deployment + Service (80 -> 8080, 554 -> 8554)
gouda/config.yaml         app settings ConfigMap + go2rtc.yaml ConfigMap
gouda/pvc.yaml            local volume for instance/, snapshots/, logs/
gouda/gouda-gaze.yaml     app + go2rtc Deployment
```

## Phase 1: prep

### 1. Image (already done for 0.1.0)

Build from committed code only, then side-load onto worker1:

```bash
# build machine, in the repo
git archive --format=tar HEAD | (mkdir -p /tmp/gg-build && tar -x -C /tmp/gg-build)
docker build -t gouda-gaze:0.1.0 /tmp/gg-build
docker save --platform linux/amd64 gouda-gaze:0.1.0 -o gouda-gaze_0.1.0.tar
scp gouda-gaze_0.1.0.tar talha@44.41.5.110:/tmp/

# worker1
sudo ctr -n k8s.io images import --platform linux/amd64 /tmp/gouda-gaze_0.1.0.tar
sudo ctr -n k8s.io images ls -q | grep gouda-gaze   # docker.io/library/gouda-gaze:0.1.0 (crictl is not installed)
```

For a new version, bump the tag (`0.1.1`), repeat, and change `image:` in
`gouda/gouda-gaze.yaml`. The pod uses `imagePullPolicy: Never`, so a missing
image shows as `ErrImageNeverPull` instead of a failed Docker Hub pull.

### 2. Copy the manifests to the master

```bash
# build machine, in the repo
scp -r k8s talha@44.41.5.100:~/
```

All following commands run on the master from `~/k8s`.

### 3. Namespaces

```bash
kubectl apply -f 00-namespaces.yaml
```

### 4. App Secret

The fake camera accepts any username and password; these only need to match
between the app and go2rtc, which both read this Secret.

```bash
kubectl -n talha-gouda create secret generic gouda-gaze-secret \
  --from-literal=SECRET_KEY="$(openssl rand -hex 32)" \
  --from-literal=CAM_USER=admin \
  --from-literal=CAM_PASS="$(openssl rand -hex 12)"
```

## Phase 2: baseline

### 5. Fake camera (start it before the app)

```bash
kubectl -n talha-camera create configmap fake-camera-api \
  --from-file=camera/mock_camera.py --from-file=camera/looper.sh \
  --from-file=camera/gouda-heart.jpg \
  --dry-run=client -o yaml | kubectl apply --server-side -f -
kubectl apply -f camera/fake-camera.yaml
kubectl -n talha-camera rollout status deploy/fake-camera
kubectl -n talha-camera logs deploy/fake-camera -c mediamtx | tail -3   # "is publishing to path 'cam/realmonitor'"
```

After editing `mock_camera.py` or `looper.sh`, or replacing `gouda-heart.jpg`, rerun the `create configmap` line and
`kubectl -n talha-camera rollout restart deploy/fake-camera`.

### 6. Gouda Gaze

```bash
kubectl apply -f gouda/config.yaml -f gouda/pvc.yaml -f gouda/gouda-gaze.yaml
kubectl -n talha-gouda rollout status deploy/gouda-gaze
kubectl -n talha-gouda logs deploy/gouda-gaze -c app | tail      # "RPC2 session acquired", "Gouda Gaze starting"
kubectl -n talha-gouda logs deploy/gouda-gaze -c go2rtc | tail
```

### 7. First admin (once)

```bash
kubectl -n talha-gouda exec -it deploy/gouda-gaze -c app -- flask --app app create-admin
```

The user database lives on the volume (`instance/gouda-gaze.db`), so the admin
survives pod restarts.

### 8. Check it works

Open `http://44.41.5.110:1122`, log in, and check:

- live view shows the gouda heart picture with an overlay (settings, P/T position, clock) (WebRTC via 44.41.5.110:8555)
- PTZ buttons, Home, snapshot, gallery, privacy on/off, stream settings

On worker1, go2rtc should be listening on 8555 TCP and UDP:

```bash
sudo ss -lntup | grep -E ':(1122|1984|8555)\b'
```

## Fake camera failure switch

```bash
kubectl -n talha-camera exec deploy/fake-camera -c api -- python /app/mock_camera.py mode          # show
kubectl -n talha-camera exec deploy/fake-camera -c api -- python /app/mock_camera.py mode error    # HTTP 500 everywhere
kubectl -n talha-camera exec deploy/fake-camera -c api -- python /app/mock_camera.py mode timeout  # stall 30 s
kubectl -n talha-camera exec deploy/fake-camera -c api -- python /app/mock_camera.py mode expire   # force RPC2 re-login once
kubectl -n talha-camera exec deploy/fake-camera -c api -- python /app/mock_camera.py mode ok
```

Every request to the fake camera is logged on the `api` container's stdout.
The admin port (8081) only listens on the pod's localhost and is not in the Service.

## Notes

- **One replica only.** The login rate limiter counts in memory and SQLite is one
  file; the Deployment uses `Recreate`.
- **Pinned to worker1.** The volume lives on worker1's disk (`/var/openebs/local`),
  and the image only exists there. If worker1 is down, so is the app.
- **Host network.** The app sees real client IPs (needed for per-IP login alerts)
  and binds 1122 and 8555 directly on worker1. `dnsPolicy: ClusterFirstWithHostNet`
  lets it resolve the fake camera's Service name.
- **go2rtc** listens on 127.0.0.1:1984 (API, as `app.py` expects) and 8555 (WebRTC).
  Its RTSP (8554) and SRTP (8443) listeners are switched off.
- **Log times are UTC** (`TZ=UTC` in the ConfigMap).
- **Starting from scratch** removes the database, snapshots and logs:
  `kubectl delete ns talha-gouda talha-camera` (the PVC goes with the namespace).
