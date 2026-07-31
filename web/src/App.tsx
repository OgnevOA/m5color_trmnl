import { useCallback, useEffect, useMemo, useState } from "react";
import { api, type DeviceInfo, type Favorite, type Meta, type Status } from "./api";
import { useToast } from "./ui";
import { StatusCard } from "./components/StatusCard";
import { Preview } from "./components/Preview";
import { Favorites } from "./components/Favorites";
import { Controls } from "./components/Controls";
import { SendContent } from "./components/SendContent";
import { Telemetry } from "./components/Telemetry";
import { Music } from "./components/Music";
import { relativeTime, titleCase } from "./format";
import { Segmented } from "./ui";

const DEVICE_KEY = "trmnl.device";
const TAB_KEY = "trmnl.tab";
const POLL_MS = 15000;

type Tab = "panel" | "music";

const TABS: { value: Tab; label: string }[] = [
  { value: "panel", label: "Control panel" },
  { value: "music", label: "Music" },
];

export interface ActionOpts {
  success?: string;
  refreshPreview?: boolean;
}

export default function App() {
  const toast = useToast();
  const [meta, setMeta] = useState<Meta | null>(null);
  const [devices, setDevices] = useState<DeviceInfo[]>([]);
  const [deviceId, setDeviceId] = useState<string | null>(null);
  const [status, setStatus] = useState<Status | null>(null);
  const [favorites, setFavorites] = useState<Favorite[]>([]);
  const [bootError, setBootError] = useState<string | null>(null);
  const [updatedAt, setUpdatedAt] = useState<Date | null>(null);
  const [previewBump, setPreviewBump] = useState(0);
  const [, forceTick] = useState(0);
  const [tab, setTab] = useState<Tab>(
    () => (localStorage.getItem(TAB_KEY) as Tab) || "panel",
  );

  const selectTab = (next: Tab) => {
    localStorage.setItem(TAB_KEY, next);
    setTab(next);
  };

  const favoriteIds = useMemo(
    () => new Set(favorites.map((f) => f.image_id)),
    [favorites],
  );

  // Initial load: meta + device list.
  useEffect(() => {
    (async () => {
      try {
        const [m, devs] = await Promise.all([api.meta(), api.devices()]);
        setMeta(m);
        setDevices(devs);
        const saved = localStorage.getItem(DEVICE_KEY);
        const initial =
          (saved && devs.some((d) => d.device_id === saved) && saved) ||
          devs[0]?.device_id ||
          null;
        setDeviceId(initial);
      } catch (e) {
        setBootError(e instanceof Error ? e.message : String(e));
      }
    })();
  }, []);

  const loadStatus = useCallback(async () => {
    if (!deviceId) return;
    try {
      const s = await api.status(deviceId);
      setStatus(s);
      setUpdatedAt(new Date());
    } catch (e) {
      toast.push(e instanceof Error ? e.message : String(e), "error");
    }
  }, [deviceId, toast]);

  const loadFavorites = useCallback(async () => {
    if (!deviceId) return;
    try {
      setFavorites(await api.favorites(deviceId));
    } catch {
      /* favorites are non-critical; leave the last known list */
    }
  }, [deviceId]);

  // Fetch on device change + poll. The poll pauses on the Music tab, which is
  // global and has its own (slower) refresh.
  useEffect(() => {
    if (!deviceId) return;
    setStatus(null);
    setFavorites([]);
    loadStatus();
    loadFavorites();
    if (tab !== "panel") return;
    const id = window.setInterval(loadStatus, POLL_MS);
    return () => window.clearInterval(id);
  }, [deviceId, tab, loadStatus, loadFavorites]);

  // Keep the "updated Ns ago" label ticking.
  useEffect(() => {
    const id = window.setInterval(() => forceTick((t) => t + 1), 1000);
    return () => window.clearInterval(id);
  }, []);

  const runAction = useCallback(
    async (fn: () => Promise<unknown>, opts?: ActionOpts) => {
      try {
        await fn();
        if (opts?.success) toast.push(opts.success, "success");
        await loadStatus();
        if (opts?.refreshPreview) setPreviewBump((b) => b + 1);
      } catch (e) {
        toast.push(e instanceof Error ? e.message : String(e), "error");
      }
    },
    [loadStatus, toast],
  );

  const toggleFavorite = useCallback(
    async (imageId: string, makeFavorite: boolean) => {
      if (!deviceId) return;
      try {
        if (makeFavorite) await api.addFavorite(deviceId, imageId);
        else await api.removeFavorite(deviceId, imageId);
        await loadFavorites();
        toast.push(
          makeFavorite ? "Added to favorites" : "Removed from favorites",
          "success",
        );
      } catch (e) {
        toast.push(e instanceof Error ? e.message : String(e), "error");
      }
    },
    [deviceId, loadFavorites, toast],
  );

  const selectDevice = (id: string) => {
    localStorage.setItem(DEVICE_KEY, id);
    setDeviceId(id);
  };

  return (
    <div className="app">
      <header className="header">
        <h1>TRMNL Control Panel</h1>
        <Segmented value={tab} options={TABS} onChange={selectTab} />
        {/* The device picker is meaningless on the Music tab: there is one
            turntable, and its history is shared by every device. */}
        {tab === "panel" && devices.length > 0 && deviceId && (
          <select
            value={deviceId}
            onChange={(e) => selectDevice(e.target.value)}
            aria-label="Select device"
          >
            {devices.map((d) => (
              <option key={d.device_id} value={d.device_id}>
                {d.device_id} ({d.device_type})
              </option>
            ))}
          </select>
        )}
        <span className="spacer" />
        {tab === "panel" && (
          <>
            <span className="meta">
              {updatedAt ? `updated ${relativeTime(updatedAt.toISOString())}` : ""}
            </span>
            <button className="btn" onClick={loadStatus} disabled={!deviceId}>
              Refresh
            </button>
          </>
        )}
      </header>

      {bootError && (
        <div className="callout danger" style={{ marginBottom: 16 }}>
          <span className="bar" />
          <div>Could not reach the backend: {bootError}</div>
        </div>
      )}

      {tab === "music" && <Music />}

      {tab === "panel" && !deviceId && !bootError && (
        <div className="muted">Loading devices...</div>
      )}

      {tab === "panel" && deviceId && meta && (
        <>
          <div className="grid layout">
            <div className="grid" style={{ gap: 16 }}>
              <StatusCard status={status} />
              <Preview
                deviceId={deviceId}
                bump={previewBump}
                status={status}
                favoriteIds={favoriteIds}
                onToggleFavorite={toggleFavorite}
              />
            </div>
            <div className="grid" style={{ gap: 16 }}>
              <Controls
                deviceId={deviceId}
                status={status}
                meta={meta}
                runAction={runAction}
              />
              <SendContent
                deviceId={deviceId}
                status={status}
                meta={meta}
                runAction={runAction}
              />
            </div>
          </div>

          <div className="section-title">Favorites</div>
          <Favorites
            deviceId={deviceId}
            favorites={favorites}
            onRemove={(id) => toggleFavorite(id, false)}
          />

          <div className="section-title">Telemetry</div>
          <Telemetry deviceId={deviceId} />

          <div className="meta" style={{ marginTop: 26 }}>
            {status ? `${titleCase(status.mode)} - ${status.device_type ?? ""}` : ""}
          </div>
        </>
      )}
    </div>
  );
}
