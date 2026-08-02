import { useState } from "react";

export type CoverSize = "sm" | "lg" | "grid";

/**
 * Album art, falling back to a lettered placeholder.
 *
 * Sleeves arrive late and sometimes not at all -- a record can be playing
 * before its cover has been fetched, and plenty of releases have no scan
 * anywhere -- so the placeholder is the normal state, not an error state.
 */
export function Cover({
  src,
  alt,
  size,
  onClick,
}: {
  src: string | null;
  alt: string;
  size: CoverSize;
  onClick?: (e: React.MouseEvent) => void;
}) {
  const [failed, setFailed] = useState(false);
  const cls = `cover cover-${size}${onClick ? " clickable" : ""}`;

  if (!src || failed) {
    return (
      <div
        className={`${cls} cover-empty`}
        onClick={onClick}
        aria-label={alt}
        title={alt}
      >
        <span>{alt.slice(0, 1).toUpperCase() || "?"}</span>
      </div>
    );
  }
  return (
    <img
      className={cls}
      src={src}
      alt={alt}
      title={alt}
      loading="lazy"
      onError={() => setFailed(true)}
      onClick={onClick}
    />
  );
}
