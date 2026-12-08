# MeetScribe 릴리스 스크립트 — 서명된 NSIS 인스톨러 + 자동 업데이트용 latest.json 생성(+선택: GitHub 게시)
# ─────────────────────────────────────────────────────────────
# 순서: ① 사이드카 PyInstaller 동결 → ② Tauri 번들 위치로 스테이징 → ③ 서명 키로 tauri build
#       → ④ latest.json 생성 → ⑤ (-Publish) gh release 생성·업로드 → ⑥ dev 사이드카 복구
#
# 사용(프로젝트 루트):
#   powershell -ExecutionPolicy Bypass -File scripts/release.ps1                 # 로컬 빌드만
#   powershell -ExecutionPolicy Bypass -File scripts/release.ps1 -Publish        # 빌드 + GitHub 릴리스 게시
#   ... -SkipFreeze      # 사이드카 코드가 안 바뀌었으면 동결 생략(기존 sidecar/dist 재사용)
#   ... -Notes "변경 내용"   # 업데이트 알림·릴리스 노트 본문
#
# 버전: src-tauri/tauri.conf.json 의 version 을 기준으로 한다. 릴리스 전에 package.json·Cargo.toml·
#       sidecar/pyproject.toml·sidecar/meetscribe/__init__.py 의 버전도 같이 올릴 것.
#
# 서명 키: C:\Users\<사용자>\.tauri\meetscribe-updater.key (비밀번호 없음). 저장소에 절대 넣지 말 것.
#   ⚠️ 이 키를 잃어버리면 이미 설치된 앱에 더 이상 업데이트를 보낼 수 없다 → 따로 백업할 것.
#   공개키는 tauri.conf.json plugins.updater.pubkey 에 들어 있다.

param(
    [switch]$Publish,
    [switch]$SkipFreeze,
    [string]$Notes = ""
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$repo = 'fkrn75/MeetScribe'
$keyPath = Join-Path $env:USERPROFILE '.tauri\meetscribe-updater.key'
$conf = Get-Content (Join-Path $root 'src-tauri\tauri.conf.json') -Raw -Encoding utf8 | ConvertFrom-Json
$ver = $conf.version
$tag = "v$ver"
Write-Host "== MeetScribe $tag 릴리스 빌드 ==" -ForegroundColor Cyan

if (-not (Test-Path $keyPath)) { throw "서명 키 없음: $keyPath (npx tauri signer generate --ci -w $keyPath)" }
if ($Publish) {
    gh auth status 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "gh 로그인이 필요합니다(gh auth login)" }
    gh release view $tag --repo $repo 2>$null | Out-Null
    if ($LASTEXITCODE -eq 0) { throw "이미 $tag 릴리스가 있습니다. 버전을 올린 뒤 다시 실행하세요." }
}

try {
    # ① 사이드카 동결(onedir, torch 는 온디맨드라 제외됨 — spec 후처리)
    if (-not $SkipFreeze) {
        Write-Host "[1/5] 사이드카 PyInstaller 동결…" -ForegroundColor Yellow
        Push-Location (Join-Path $root 'sidecar')
        & .\.venv\Scripts\python.exe -m PyInstaller meetscribe-sidecar.spec --noconfirm --clean
        if ($LASTEXITCODE -ne 0) { Pop-Location; throw "PyInstaller 실패" }
        Pop-Location
    } else {
        Write-Host "[1/5] 동결 생략(-SkipFreeze)" -ForegroundColor DarkGray
    }

    # ② 스테이징(dist → src-tauri/binaries + resources/_internal)
    Write-Host "[2/5] 스테이징…" -ForegroundColor Yellow
    & (Join-Path $PSScriptRoot 'stage-sidecar-bundle.ps1')

    # ③ 서명 빌드 — 키 내용을 환경변수로 넘기면 tauri 가 .exe.sig 를 함께 만든다.
    Write-Host "[3/5] tauri build(NSIS + 업데이트 서명)…" -ForegroundColor Yellow
    $env:TAURI_SIGNING_PRIVATE_KEY = Get-Content $keyPath -Raw
    $env:TAURI_SIGNING_PRIVATE_KEY_PASSWORD = ''
    npm run tauri build -- --bundles nsis
    if ($LASTEXITCODE -ne 0) { throw "tauri build 실패" }
}
finally {
    Remove-Item Env:TAURI_SIGNING_PRIVATE_KEY -ErrorAction SilentlyContinue
    Remove-Item Env:TAURI_SIGNING_PRIVATE_KEY_PASSWORD -ErrorAction SilentlyContinue
    # ⑥ 개발용 사이드카(venv 런처)로 복구 — 다음 `npm run tauri dev` 가 바로 동작하도록.
    $dev = Join-Path $PSScriptRoot 'setup-dev-sidecar.ps1'
    if (Test-Path $dev) { & $dev | Out-Null }
}

# ④ latest.json — 설치된 앱이 확인하는 업데이트 정보(버전·서명·다운로드 주소)
Write-Host "[4/5] latest.json 생성…" -ForegroundColor Yellow
$nsisDir = Join-Path $root 'src-tauri\target\release\bundle\nsis'
$setupName = "MeetScribe_${ver}_x64-setup.exe"
$setup = Join-Path $nsisDir $setupName
$sig = "$setup.sig"
if (-not (Test-Path $setup)) { throw "인스톨러 없음: $setup" }
if (-not (Test-Path $sig)) { throw "서명 파일 없음: $sig (createUpdaterArtifacts·서명 키 확인)" }
if (-not $Notes) { $Notes = "MeetScribe $tag" }
$latest = [ordered]@{
    version  = $ver
    notes    = $Notes
    pub_date = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
    platforms = [ordered]@{
        'windows-x86_64' = [ordered]@{
            signature = (Get-Content $sig -Raw).Trim()
            url       = "https://github.com/$repo/releases/download/$tag/$setupName"
        }
    }
}
$latestPath = Join-Path $nsisDir 'latest.json'
[IO.File]::WriteAllText($latestPath, ($latest | ConvertTo-Json -Depth 5), [Text.UTF8Encoding]::new($false))
$mb = "{0:N0}" -f ((Get-Item $setup).Length / 1MB)
Write-Host "  인스톨러: $setup ($mb MB)" -ForegroundColor Green
Write-Host "  업데이트: $latestPath" -ForegroundColor Green

# ⑤ GitHub 릴리스 게시(선택). 자산명은 ASCII 로(한글 파일명은 GitHub 가 망가뜨림).
if ($Publish) {
    Write-Host "[5/5] GitHub 릴리스 $tag 게시…" -ForegroundColor Yellow
    $manual = Join-Path $env:TEMP 'MeetScribe-manual-ko.html'
    Copy-Item (Join-Path $root 'docs\사용법.html') $manual -Force
    # 노트는 파일로 넘긴다 — PowerShell 5.1 은 따옴표·줄바꿈이 든 인자를 쪼개 gh 가 오인한다.
    $notesFile = Join-Path $env:TEMP "meetscribe-$tag-notes.md"
    [IO.File]::WriteAllText($notesFile, $Notes, [Text.UTF8Encoding]::new($false))
    gh release create $tag $setup $latestPath "$manual#Manual (Korean)" --repo $repo --target main --title "MeetScribe $tag" --notes-file $notesFile
    if ($LASTEXITCODE -ne 0) { throw "gh release create 실패" }
    Write-Host "게시 완료: https://github.com/$repo/releases/tag/$tag" -ForegroundColor Cyan
} else {
    Write-Host "[5/5] 게시 생략(-Publish 로 GitHub 에 올림)" -ForegroundColor DarkGray
}
