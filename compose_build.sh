#!/bin/sh
# HVAccRM 增量重建脚本（部署辅助，<不是业务代码>）
#
# 用法：上传到「含 docker-compose.yml 的部署目录」后，用 docker:cli 容器执行：
#   docker container create --image docker:cli --name <name> \
#     --mount /var/run/docker.sock:/var/run/docker.sock:rw \
#     --mount <宿主机部署根目录>:<宿主机部署根目录>:rw \
#     --cmd sh --cmd <宿主机部署目录>/compose_build.sh --start --yes
# 然后读 <宿主机部署目录>/build_result.log（或另起 http server 读）。
#
# ⚠️ 每次部署前：把下面这行的 tag 更新为「当前线上版本号」，
#    以便新版本出问题时能 docker image tag <tag> hvaccrm:local 一键回滚。
#
# ⚠️⚠️ 上传文件必须带 `--overwrite replace`：
#    trim-cli file upload 默认 overwrite=rename，目标同名时会**静默改名成 xxx_1.py**，
#    原文件不动 → build 用的还是旧代码 → 版本号不变、白跑一次（v1.16.3 踩过）。
#    正确写法：trim-cli ... file upload <remoteDir> <localFile> --overwrite replace --yes
#
# 📌 健康检查「文件名即数据」通道：沙箱有时连不上 NAS 的 Docker 映射端口，
#    读不到 build_result.log 正文，所以把 /health 结果编码进文件名，
#    外部列一下部署目录即可读回版本号与状态（文件名形如 health_statusokdbtrueversionX.Y.Z.txt）。
# 路径不写死：取脚本自身所在目录，放到哪个部署目录都能直接跑
# （前提是容器里该路径与宿主机一致，见上面 --mount 的写法）。
DIR=$(cd "$(dirname "$0")" && pwd)
cd "$DIR" || exit 1
exec > $DIR/build_result.log 2>&1

echo "===== START BUILD $(date -Iseconds) ====="
docker image tag hvaccrm:local hvaccrm:pre-1.18.3

echo "===== docker compose build ====="
docker compose -f docker-compose.yml -p hvaccrm build 2>&1
BUILD_EXIT=$?
echo "BUILD_EXIT=$BUILD_EXIT"
if [ "$BUILD_EXIT" -ne 0 ]; then
  echo "MARKER=BUILD_FAIL"
  rm -f $DIR/health_*.txt
  : > $DIR/marker_BUILD_FAIL.txt
  exit 0
fi

echo "===== docker compose up -d ====="
docker compose -f docker-compose.yml -p hvaccrm up -d 2>&1
UP_EXIT=$?
echo "UP_EXIT=$UP_EXIT"
if [ "$UP_EXIT" -ne 0 ]; then
  echo "MARKER=UP_FAIL"
  rm -f $DIR/health_*.txt
  : > $DIR/marker_UP_FAIL.txt
  exit 0
fi

echo "===== final state ====="
docker image ls hvaccrm 2>&1 | head -6 || true
docker container ls 2>&1 | head -6 || true
echo "MARKER=BUILD_OK"

echo "===== health check（文件名即数据） ====="
rm -f $DIR/health_*.txt
# 容器起来到应用能响应有几十秒窗口，直接查会拿到 Connection refused（曾写出误导性的
# health_Traceback*.txt），这里最多重试 12 次 × 5 秒。
H=""
i=0
while [ $i -lt 12 ]; do
  H=$(docker exec hvaccrm python3 -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=8).read().decode())" 2>&1)
  case "$H" in
    *'"status":"ok"'*) break ;;
  esac
  i=$((i + 1))
  sleep 5
done
echo "HEALTH=$H"
SAFE=$(printf '%s' "$H" | tr -cd 'A-Za-z0-9._-' | cut -c1-150)
: > "$DIR/health_${SAFE}.txt"
IMG=$(docker inspect hvaccrm --format '{{.Image}}' 2>&1 | tr -cd 'a-f0-9' | cut -c1-16)
: > "$DIR/imgid_${IMG}.txt"
echo "MARKER=VERIFY_DONE"
echo "===== END BUILD $(date -Iseconds) ====="
exit 0
