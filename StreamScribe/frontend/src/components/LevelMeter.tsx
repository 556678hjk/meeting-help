export function LevelMeter({ level }: { level: number }) {
  // RMS 0–~0.3 對應到 0–100%，用平方根讓小聲時也看得到
  const pct = Math.min(100, Math.sqrt(level / 0.3) * 100);
  return (
    <div className="meter" title="麥克風音量" aria-label="麥克風音量">
      <div style={{ width: `${pct}%` }} />
    </div>
  );
}
