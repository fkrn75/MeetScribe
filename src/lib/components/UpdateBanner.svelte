<script lang="ts">
  // 자동 업데이트 배너.
  // 동작: 앱 시작 시 GitHub Releases(latest.json)를 조용히 확인 → 새 버전이 있으면 백그라운드로
  // 내려받음 → 다 받으면 "재시작해서 업데이트" 버튼 표시. 회의록 변환 중(busy)에는 버튼을 막아
  // 작업이 끊기지 않게 한다. 확인·다운로드 실패(오프라인 등)는 조용히 무시한다.
  import { onMount } from "svelte";
  import { invoke } from "@tauri-apps/api/core";
  import { check, type Update } from "@tauri-apps/plugin-updater";
  import { relaunch } from "@tauri-apps/plugin-process";

  let { busy = false }: { busy?: boolean } = $props();

  type Phase = "idle" | "downloading" | "ready" | "installing" | "error";
  let phase = $state<Phase>("idle");
  let version = $state("");
  let received = $state(0);
  let total = $state(0);
  let errorMsg = $state("");
  let update: Update | null = null;

  // Tauri 창 안에서만 동작(브라우저 개발 미리보기에서는 건너뜀).
  const inTauri = typeof window !== "undefined" && "__TAURI_INTERNALS__" in window;

  onMount(() => {
    if (!inTauri) return;
    void startCheck();
  });

  async function startCheck() {
    try {
      update = await check();
      if (!update) return; // 최신 버전
      version = update.version;
      phase = "downloading";
      await update.download((ev) => {
        if (ev.event === "Started") total = ev.data.contentLength ?? 0;
        else if (ev.event === "Progress") received += ev.data.chunkLength;
      });
      phase = "ready";
    } catch (e) {
      // 네트워크 없음·GitHub 일시 오류 등 — 사용자를 방해하지 않고 다음 실행 때 다시 확인.
      console.warn("[updater] 업데이트 확인/다운로드 실패:", e);
      phase = "idle";
    }
  }

  async function installNow() {
    if (!update || busy) return;
    phase = "installing";
    try {
      // 설치 프로그램이 사이드카 파일을 덮어쓸 수 있도록 먼저 사이드카를 종료한다.
      await invoke("stop_sidecar");
      // Windows: 설치 프로그램(passive)을 띄우고 앱은 즉시 종료 → 설치 후 새 버전이 자동 실행.
      await update.install();
      // (다른 OS 대비) 설치가 끝나고도 살아 있으면 직접 재시작.
      await relaunch();
    } catch (e) {
      errorMsg = String(e);
      phase = "error";
    }
  }

  const pct = $derived(total > 0 ? Math.min(100, Math.round((received / total) * 100)) : 0);
</script>

{#if phase === "downloading"}
  <div class="upd">
    <span>새 버전 v{version}을 내려받는 중… {total > 0 ? `${pct}%` : ""}</span>
  </div>
{:else if phase === "ready"}
  <div class="upd ready">
    <span>새 버전 v{version}이 준비됐습니다.</span>
    <button class="upd-btn" disabled={busy} onclick={installNow}>재시작해서 업데이트</button>
    {#if busy}<span class="upd-hint">변환이 끝나면 누를 수 있습니다</span>{/if}
  </div>
{:else if phase === "installing"}
  <div class="upd"><span>업데이트 설치를 시작합니다. 잠시 후 앱이 다시 열립니다…</span></div>
{:else if phase === "error"}
  <div class="upd err">
    <span>업데이트 설치 실패: {errorMsg}</span>
    <button class="upd-btn" onclick={() => (phase = "ready")}>다시 시도</button>
  </div>
{/if}

<style>
  .upd {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 8px 12px;
    margin: 10px 16px 0;
    padding: 10px 14px;
    border-radius: 10px;
    font-size: 13px;
    color: var(--text, #e6e9ef);
    background: #1f2a3d;
    border: 1px solid #2f4466;
  }
  .upd.ready {
    background: #1d3326;
    border-color: #2e5a3d;
  }
  .upd.err {
    background: #3a2020;
    border-color: #6a3030;
  }
  .upd-btn {
    padding: 6px 12px;
    border-radius: 8px;
    border: none;
    background: var(--accent, #3b6fd4);
    color: #fff;
    font-size: 13px;
    font-weight: 600;
    cursor: pointer;
  }
  .upd-btn:disabled {
    opacity: 0.45;
    cursor: not-allowed;
  }
  .upd-hint {
    font-size: 12px;
    color: var(--muted, #9aa3ad);
  }
</style>
