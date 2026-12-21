import { useEffect, useRef } from "react";
import { fetchLiveWorkspace, saveLiveWorkspace } from "@/api/queries";
import type { Camera } from "@/api/types";
import { fromSaved, toSaved } from "./arrangement";
import { useLiveStore } from "./store";

const SAVE_DELAY_MS = 600;

/**
 * Restore the signed-in user's Live workspace once cameras are known, then keep
 * it saved on the server. Audio is never restored.
 */
export function useLiveWorkspacePersistence(cameras: Camera[] | undefined) {
  const restored = useLiveStore(store => store.restored);
  // While an alarm layout is shown, the person's own arrangement is the one it will return to.
  const arrangement = useLiveStore(store => store.alarmLayout?.saved.arrangement ?? store.arrangement);
  const sidebarOpen = useLiveStore(store => store.sidebarOpen);
  const dewarp = useLiveStore(store => store.dewarp);

  useEffect(() => {
    if (restored || !cameras) return;
    const controller = new AbortController();
    const available = new Set(cameras.filter(camera => !camera.archived_at).map(camera => camera.id));
    fetchLiveWorkspace(controller.signal)
      .then(saved => {
        const arrangement = saved.camera_ids === null ? { mode: "auto" as const, order: [], slots: [] } : fromSaved({ ...saved, camera_ids: saved.camera_ids }, available);
        useLiveStore.getState().restore(arrangement, !saved.sidebar_collapsed, saved.dewarp ?? {});
      })
      .catch(() => {
        if (!controller.signal.aborted) useLiveStore.getState().restore(useLiveStore.getState().arrangement, true);
      });
    return () => controller.abort();
  }, [cameras, restored]);

  // What the server holds, as text: the workspace as it was restored, then each save. Opening Live used to write the arrangement it had
  // just read back to the server, every time (#738).
  const held = useRef<string | null>(null);

  useEffect(() => {
    if (!restored) {
      held.current = null;
      return;
    }
    const state = { ...toSaved(arrangement, dewarp), sidebar_collapsed: !sidebarOpen };
    const text = JSON.stringify(state);
    if (held.current === null) {
      held.current = text;  // As restored: nothing has been changed yet
      return;
    }
    if (held.current === text) return;
    const timer = window.setTimeout(() => {
      held.current = text;
      void saveLiveWorkspace(state).catch(() => { held.current = ""; });  // Not saved: the next change is sent whatever it is
    }, SAVE_DELAY_MS);
    return () => window.clearTimeout(timer);
  }, [arrangement, sidebarOpen, dewarp, restored]);
}
