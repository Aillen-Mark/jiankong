# =============================================================================
# 部署「课堂出勤 v2」到生产服务器（只动 web/ 静态文件，不重启任何服务）
# -----------------------------------------------------------------------------
# 为什么不用 systemctl restart：本次只替换 web 目录下的静态文件
#   （index.html / attendance-v2.{html,js,css} / assets/app.js），
#   server.py 每次请求都从磁盘读文件，改静态文件不需要重启 reid-web。
#
# 做的事：
#   1) 本地打包 web/ 下 5 个文件
#   2) scp 到 /tmp
#   3) 远端先备份被覆盖的文件（.<ts>.bak），再解包
#   4) 本地 md5 与远端 md5 逐个对比，不一致立即报错退出
#   5) 只读自检：四个服务状态 + 对新页面发一次 HTTP 请求确认 200
#
# 用法（本机，Windows PowerShell 5.1 / pwsh 7 均可）：
#   powershell -ExecutionPolicy Bypass -File deploy\deploy_attendance_v2.ps1 -DryRun
#   powershell -ExecutionPolicy Bypass -File deploy\deploy_attendance_v2.ps1
#   powershell -ExecutionPolicy Bypass -File deploy\deploy_attendance_v2.ps1 -Target root@<SERVER_HOST>
#
# 回滚：脚本结束时会把带时间戳的回滚命令原样打印，复制即用。
# =============================================================================
[CmdletBinding()]
param(
  [string]$Target     = "<SSH_USER>@<SERVER_HOST>",
  [string]$RemoteRoot = "/opt/reid-web",
  [string]$WebPort    = "8090",
  [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$OutputEncoding = New-Object System.Text.UTF8Encoding $false

$root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$web  = Join-Path $root "web"

# 注意：一律用正斜杠，Windows 自带 bsdtar 会把它们原样写进归档，远端解包才不会出现反斜杠文件名
$files = @(
  "index.html",
  "attendance-v2.html",
  "assets/app.js",
  "assets/attendance-v2.js",
  "assets/attendance-v2.css"
)

function Log($m)  { Write-Host "[deploy] $m" -ForegroundColor Cyan }
function Warn($m) { Write-Host "[warn  ] $m" -ForegroundColor Yellow }
function Die($m)  { Write-Host "[fail  ] $m" -ForegroundColor Red; exit 1 }

# ---------------------------------------------------------------- 0. 本地检查
foreach ($f in $files) {
  if (-not (Test-Path (Join-Path $web $f))) { Die "本地缺文件：web/$f" }
}
Log "本地仓库：$root"

if (Get-Command node -ErrorAction SilentlyContinue) {
  foreach ($js in @("assets/attendance-v2.js", "assets/app.js")) {
    node --check (Join-Path $web $js)
    if ($LASTEXITCODE -ne 0) { Die "$js 语法检查失败" }
  }
  Log "node --check 通过（app.js / attendance-v2.js）"
} else {
  Warn "本机没有 node，跳过 JS 语法检查"
}

$localMd5 = @{}
foreach ($f in $files) {
  $localMd5[$f] = (Get-FileHash (Join-Path $web $f) -Algorithm MD5).Hash.ToLower()
  Log ("  {0,-28} {1}" -f $f, $localMd5[$f])
}

$ts  = Get-Date -Format "yyyyMMdd-HHmmss"
$tgz = Join-Path $env:TEMP ("att-v2-" + $ts + ".tgz")
Push-Location $web
try {
  & tar -czf $tgz $files
  if ($LASTEXITCODE -ne 0) { Die "tar 打包失败" }
} finally { Pop-Location }
Log ("打包 {0}（{1:N0} 字节）" -f $tgz, (Get-Item $tgz).Length)

# ---------------------------------------------------------------- 远端脚本
$remoteScript = @'
set -e
TS="__TS__"
ROOT="__ROOT__"
PKG="__PKG__"
cd "$ROOT"
echo "-- 备份将被覆盖的文件"
for f in index.html attendance-v2.html assets/app.js assets/attendance-v2.js assets/attendance-v2.css; do
  if [ -f "web/$f" ]; then
    cp -a "web/$f" "web/$f.$TS.bak"
    echo "   backup web/$f -> web/$f.$TS.bak"
  else
    echo "   new    web/$f"
  fi
done
echo "-- 解包"
tar -xzf "$PKG" -C web
echo "-- 远端 md5"
md5sum web/index.html web/attendance-v2.html web/assets/app.js web/assets/attendance-v2.js web/assets/attendance-v2.css
echo "-- HTTP 自检"
for u in "/" "/attendance-v2.html" "/assets/attendance-v2.js" "/api/attendance?date=$(date +%F)"; do
  printf '   GET %-34s -> ' "$u"
  curl -s -o /dev/null -w "%{http_code}\n" "http://127.0.0.1:__PORT__$u" || true
done
echo "-- 服务状态（只读，不重启）"
systemctl is-active reid-web camera-hub face-worker count-worker 2>/dev/null | paste -sd' ' -
echo "-- 回滚命令"
echo "   cd $ROOT/web && for f in index.html attendance-v2.html assets/app.js assets/attendance-v2.js assets/attendance-v2.css; do [ -f \"\$f.$TS.bak\" ] && cp -a \"\$f.$TS.bak\" \"\$f\"; done"
rm -f "$PKG"
'@

$remoteScript = $remoteScript.Replace("__TS__", $ts).Replace("__ROOT__", $RemoteRoot).Replace("__PKG__", ("/tmp/att-v2-" + $ts + ".tgz")).Replace("__PORT__", $WebPort)

$remoteScriptPath = Join-Path $env:TEMP ("att-v2-" + $ts + ".remote.sh")
[IO.File]::WriteAllText($remoteScriptPath, ($remoteScript -replace "`r`n", "`n"), (New-Object System.Text.UTF8Encoding $false))

if ($DryRun) {
  Warn "dry-run：只打印，不执行"
  Log ("将执行：scp -q " + $tgz + " " + $Target + ":/tmp/att-v2-" + $ts + ".tgz")
  Log ("然后：ssh " + $Target + " bash -s  <  " + $remoteScriptPath)
  Write-Host "`n--- 远端脚本 ---" -ForegroundColor DarkGray
  Write-Host $remoteScript
  exit 0
}

# ---------------------------------------------------------------- 上传 + 执行
Log "上传（第 1 次输密码）"
& scp -q $tgz ($Target + ":/tmp/att-v2-" + $ts + ".tgz")
if ($LASTEXITCODE -ne 0) { Die "scp 失败" }

Log "远端执行（第 2 次输密码）"
$out = (Get-Content -Raw $remoteScriptPath | & ssh $Target "bash -s" 2>&1 | Out-String)
Write-Host $out

# ---------------------------------------------------------------- 双向 md5
Log "md5 双向对比"
$remoteMd5 = @{}
foreach ($line in ($out -split "`n")) {
  if ($line -match '^\s*([0-9a-f]{32})\s+(\S+)\s*$') { $remoteMd5[$Matches[2]] = $Matches[1] }
}
$bad = 0
foreach ($f in $files) {
  $key = "web/" + $f
  $r = $remoteMd5[$key]
  if (-not $r) { Warn "远端没读到 $key 的 md5"; $bad++; continue }
  if ($r -ne $localMd5[$f]) { Warn ("md5 不一致 " + $key + "  本地 " + $localMd5[$f] + "  远端 " + $r); $bad++ }
  else { Log ("  ok " + $key + "  " + $r) }
}
if ($bad -gt 0) { Die ("有 " + $bad + " 个文件 md5 不一致；备份仍在 web/*.bak。" + $ts + "，可回滚") }

Log "部署完成"
Log ("  真实页面：http://<SERVER_HOST>:" + $WebPort + "/#/attendance")
Log ("  演示数据：http://<SERVER_HOST>:" + $WebPort + "/?demo=1#/attendance")
Log ("  独立原型：http://<SERVER_HOST>:" + $WebPort + "/attendance-v2.html")
