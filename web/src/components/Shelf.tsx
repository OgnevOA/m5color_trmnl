import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  api,
  type Candidate,
  type ShelfPayload,
  type ShelfRecord,
} from "../api";
import { Button, Card, Modal, useToast } from "../ui";
import { Cover } from "./Cover";
import { calendarDate, duration } from "../format";

/** Typing pause before a search fires, in ms. The catalogue is rate-limited. */
const SEARCH_DEBOUNCE_MS = 450;

function coverFor(record: ShelfRecord): string | null {
  return record.has_cover ? api.music.coverUrl(`shelf-${record.key}`) : null;
}

function playsLine(record: ShelfRecord): string {
  const plays = record.plays;
  if (!plays || !plays.spins) return "never played";
  const spins = `${plays.spins} spin${plays.spins === 1 ? "" : "s"}`;
  return `${spins} · ${duration(plays.seconds)} · last ${calendarDate(plays.last)}`;
}

// --- One record in the collection grid --------------------------------------
function RecordTile({
  record,
  onOpen,
}: {
  record: ShelfRecord;
  onOpen: () => void;
}) {
  return (
    <button className="shelf-tile" onClick={onOpen} title={record.album}>
      <Cover src={coverFor(record)} alt={record.album} size="grid" />
      <div className="shelf-tile-name">{record.album}</div>
      <div className="shelf-tile-artist">
        {record.artist ?? "unknown artist"}
        {record.year ? ` · ${record.year}` : ""}
      </div>
      <div className="shelf-tile-plays">{playsLine(record)}</div>
      {!record.enriched && <span className="shelf-tile-badge">no details yet</span>}
    </button>
  );
}

// --- The detail dialog for one record ---------------------------------------
function RecordDialog({
  record,
  onClose,
  onChanged,
}: {
  record: ShelfRecord;
  onClose: () => void;
  onChanged: (shelf: ShelfPayload) => void;
}) {
  const toast = useToast();
  const [busy, setBusy] = useState<"refresh" | "save" | "remove" | null>(null);
  const [album, setAlbum] = useState(record.album);
  const [artist, setArtist] = useState(record.artist ?? "");
  const [aliases, setAliases] = useState(record.aliases.join(" | "));

  const dirty =
    album !== record.album ||
    artist !== (record.artist ?? "") ||
    aliases !== record.aliases.join(" | ");

  const run = async (
    what: "refresh" | "save" | "remove",
    action: () => Promise<ShelfPayload>,
    done: string,
  ) => {
    setBusy(what);
    try {
      onChanged(await action());
      toast.push(done, "success");
      if (what !== "save") onClose();
    } catch (e) {
      toast.push(e instanceof Error ? e.message : String(e), "error");
    } finally {
      setBusy(null);
    }
  };

  const save = () =>
    run(
      "save",
      async () =>
        (
          await api.music.editRecord(record.key, {
            album: album.trim(),
            artist: artist.trim() || null,
            aliases: aliases
              .split("|")
              .map((a) => a.trim())
              .filter(Boolean),
          })
        ).shelf,
      "Saved",
    );

  const refresh = () =>
    run(
      "refresh",
      async () =>
        (await api.music.editRecord(record.key, { refresh: true })).shelf,
      "Re-read from the catalogue",
    );

  const remove = () =>
    run(
      "remove",
      async () => (await api.music.removeRecord(record.key)).shelf,
      `${record.album} taken off the shelf`,
    );

  const plays = record.plays;

  return (
    <Modal
      title={record.album}
      onClose={onClose}
      footer={
        <>
          <Button variant="danger" onClick={remove} busy={busy === "remove"}>
            Remove
          </Button>
          <span className="spacer" />
          <Button onClick={refresh} busy={busy === "refresh"}>
            Re-read details
          </Button>
          <Button
            variant="primary"
            onClick={save}
            busy={busy === "save"}
            disabled={!dirty || !album.trim()}
          >
            Save
          </Button>
        </>
      }
    >
      <div className="shelf-detail">
        <Cover src={coverFor(record)} alt={record.album} size="lg" />
        <div className="shelf-detail-meta">
          <div className="shelf-detail-line">
            {[
              record.artist,
              record.year,
              record.format,
              record.label,
            ]
              .filter(Boolean)
              .join(" · ") || "no details yet"}
          </div>
          <div className="muted small">
            {plays && plays.spins
              ? `${plays.spins} spin${plays.spins === 1 ? "" : "s"}, ` +
                `${plays.tracks} tracks, ${duration(plays.seconds)} total. ` +
                `First ${calendarDate(plays.first)}, last ${calendarDate(plays.last)}.`
              : "Not played since the history began."}
          </div>

          <label className="field">
            <span>Album</span>
            <input value={album} onChange={(e) => setAlbum(e.target.value)} />
          </label>
          <label className="field">
            <span>Artist</span>
            <input value={artist} onChange={(e) => setArtist(e.target.value)} />
          </label>
          <label className="field">
            <span>Also known as</span>
            <input
              value={aliases}
              placeholder="separate with |"
              onChange={(e) => setAliases(e.target.value)}
            />
          </label>
          <div className="muted small">
            Aliases catch the names Shazam uses instead: a retitling, a
            soundtrack's full mouthful, a transliteration.
          </div>
        </div>
      </div>

      {record.tracks.length > 0 && (
        <div className="shelf-tracks">
          <div className="shelf-tracks-head">
            {record.tracks.length} tracks
            {record.discs > 1 ? ` on ${record.discs} discs` : ""}
          </div>
          <ol>
            {record.tracks.map((track, index) => (
              <li key={`${track}-${index}`}>{track}</li>
            ))}
          </ol>
          <div className="muted small">
            This is what identifies a play: a track from this list is this
            record, whatever Shazam decides to call the album it came off.
          </div>
        </div>
      )}
    </Modal>
  );
}

// --- Search and add ---------------------------------------------------------
function AddDialog({
  onClose,
  onAdded,
}: {
  onClose: () => void;
  onAdded: (shelf: ShelfPayload, record: ShelfRecord) => void;
}) {
  const toast = useToast();
  const [album, setAlbum] = useState("");
  const [artist, setArtist] = useState("");
  const [results, setResults] = useState<Candidate[] | null>(null);
  const [searching, setSearching] = useState(false);
  const [adding, setAdding] = useState<string | null>(null);
  // Only the newest search may write results; a slow earlier one is stale.
  const latest = useRef(0);

  useEffect(() => {
    const query = album.trim();
    if (query.length < 2) {
      setResults(null);
      return;
    }
    const seq = ++latest.current;
    const timer = window.setTimeout(async () => {
      setSearching(true);
      try {
        const found = await api.music.searchCatalogue(query, artist.trim());
        if (seq === latest.current) setResults(found);
      } catch (e) {
        if (seq === latest.current) {
          setResults([]);
          toast.push(e instanceof Error ? e.message : String(e), "error");
        }
      } finally {
        if (seq === latest.current) setSearching(false);
      }
    }, SEARCH_DEBOUNCE_MS);
    return () => window.clearTimeout(timer);
  }, [album, artist, toast]);

  const add = async (candidate: Candidate | null) => {
    const title = candidate?.album ?? album.trim();
    if (!title) return;
    setAdding(candidate?.id ?? "manual");
    try {
      const { record, shelf } = await api.music.addRecord({
        album: title,
        artist: candidate?.artist ?? artist.trim() ?? null,
        release_group_id: candidate?.id ?? null,
      });
      onAdded(shelf, record);
      toast.push(`${record.album} added to the shelf`, "success");
      onClose();
    } catch (e) {
      toast.push(e instanceof Error ? e.message : String(e), "error");
    } finally {
      setAdding(null);
    }
  };

  return (
    <Modal
      title="Add a record"
      onClose={onClose}
      footer={
        <>
          <span className="muted small">
            Sleeve, year and track list come from MusicBrainz.
          </span>
          <span className="spacer" />
          <Button
            onClick={() => add(null)}
            busy={adding === "manual"}
            disabled={!album.trim()}
          >
            Add without picking
          </Button>
        </>
      }
    >
      <div className="shelf-search">
        <label className="field">
          <span>Album</span>
          <input
            autoFocus
            value={album}
            placeholder="Selling England by the Pound"
            onChange={(e) => setAlbum(e.target.value)}
          />
        </label>
        <label className="field">
          <span>Artist</span>
          <input
            value={artist}
            placeholder="Genesis"
            onChange={(e) => setArtist(e.target.value)}
          />
        </label>
      </div>

      {/* Reserved height: results arriving must not resize a centred dialog
          out from under the pointer. */}
      <div className="shelf-results-area">
        {searching && (
          <div className="muted small">Searching the catalogue...</div>
        )}

        {results !== null && !searching && results.length === 0 && (
          <div className="muted small">
            Nothing found. Try the artist as well, or add it by name and correct
            the details later.
          </div>
        )}

        {results !== null && results.length > 0 && (
          <div className="shelf-results">
            {results.map((candidate) => (
              <div className="shelf-result" key={candidate.id}>
                <Cover
                  src={api.music.candidateCoverUrl(candidate.id)}
                  alt={candidate.album}
                  size="sm"
                />
                <div className="shelf-result-text">
                  <div className="shelf-result-name">{candidate.album}</div>
                  <div className="muted small">
                    {[candidate.artist, candidate.year, candidate.type]
                      .filter(Boolean)
                      .join(" · ")}
                  </div>
                </div>
                <Button
                  variant="primary"
                  onClick={() => add(candidate)}
                  busy={adding === candidate.id}
                >
                  Add
                </Button>
              </div>
            ))}
          </div>
        )}
      </div>
    </Modal>
  );
}

// --- Bulk text editing ------------------------------------------------------
function TextDialog({
  shelf,
  onClose,
  onSaved,
}: {
  shelf: ShelfPayload;
  onClose: () => void;
  onSaved: (shelf: ShelfPayload) => void;
}) {
  const toast = useToast();
  const [draft, setDraft] = useState(shelf.text);
  const [saving, setSaving] = useState(false);

  const save = async () => {
    setSaving(true);
    try {
      const saved = await api.music.saveShelf(draft);
      onSaved(saved);
      toast.push(`Shelf saved - ${saved.records.length} records`, "success");
      onClose();
    } catch (e) {
      toast.push(e instanceof Error ? e.message : String(e), "error");
    } finally {
      setSaving(false);
    }
  };

  return (
    <Modal
      title="Edit the shelf as text"
      onClose={onClose}
      footer={
        <>
          <span className="spacer" />
          <Button onClick={onClose}>Cancel</Button>
          <Button variant="primary" onClick={save} busy={saving}>
            Save
          </Button>
        </>
      }
    >
      <textarea
        className="shelf-editor"
        value={draft}
        spellCheck={false}
        onChange={(e) => setDraft(e.target.value)}
      />
      <div className="muted small">
        One record per line: <code>Artist - Album | alias</code>. Sleeves and
        track lists already looked up are kept; anything new is looked up in the
        background. Saving re-groups the whole history - nothing is baked into
        the stored plays.
      </div>
    </Modal>
  );
}

// --- The collection ---------------------------------------------------------
export function Shelf({ onChanged }: { onChanged: () => void }) {
  const [shelf, setShelf] = useState<ShelfPayload | null>(null);
  const [open, setOpen] = useState<string | null>(null);
  const [dialog, setDialog] = useState<"add" | "text" | null>(null);

  const load = useCallback(() => {
    api.music
      .shelf()
      .then(setShelf)
      .catch(() => setShelf(null));
  }, []);

  useEffect(load, [load]);

  const applied = useCallback(
    (next: ShelfPayload) => {
      setShelf(next);
      onChanged();
    },
    [onChanged],
  );

  const pending = useMemo(
    () => (shelf?.records ?? []).filter((r) => !r.enriched).length,
    [shelf],
  );

  if (!shelf) return null;
  const current = shelf.records.find((r) => r.key === open) ?? null;

  return (
    <Card
      title={`Shelf (${shelf.records.length} records)`}
      trailing={
        <div className="row">
          <Button onClick={() => setDialog("text")}>Edit as text</Button>
          <Button variant="primary" onClick={() => setDialog("add")}>
            Add record
          </Button>
        </div>
      }
    >
      {shelf.records.length === 0 ? (
        <div className="muted">
          Nothing on the shelf yet. Add the records you own and the history will
          start naming them correctly.
        </div>
      ) : (
        <div className="shelf-grid">
          {shelf.records.map((record) => (
            <RecordTile
              key={record.key}
              record={record}
              onOpen={() => setOpen(record.key)}
            />
          ))}
        </div>
      )}

      {pending > 0 && (
        <div className="muted small">
          Looking up {pending} record{pending === 1 ? "" : "s"} in the
          background; sleeves and track lists appear as they arrive.
        </div>
      )}

      {current && (
        <RecordDialog
          record={current}
          onClose={() => setOpen(null)}
          onChanged={applied}
        />
      )}
      {dialog === "add" && (
        <AddDialog onClose={() => setDialog(null)} onAdded={applied} />
      )}
      {dialog === "text" && (
        <TextDialog
          shelf={shelf}
          onClose={() => setDialog(null)}
          onSaved={applied}
        />
      )}
    </Card>
  );
}
