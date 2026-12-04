import { useEffect, useState } from "react";

/** Seconds left from a Retry-After value; 0 when the wait is over. */
export function useRetryCountdown(): [number, (seconds: number | undefined) => void] {
  const [until, setUntil] = useState(0);
  const [left, setLeft] = useState(0);
  useEffect(() => {
    if (!until) return;
    const tick = () => {
      const remaining = Math.max(0, Math.ceil((until - Date.now()) / 1000));
      setLeft(remaining);
      if (remaining === 0) setUntil(0);
    };
    tick();
    const id = setInterval(tick, 500);
    return () => clearInterval(id);
  }, [until]);
  return [left, (seconds) => setUntil(seconds ? Date.now() + seconds * 1000 : 0)];
}
