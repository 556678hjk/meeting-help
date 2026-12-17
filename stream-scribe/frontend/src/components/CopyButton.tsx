import { useState } from 'react';

export function CopyButton({ text, label = '複製全文' }: { text: string; label?: string }) {
  const [done, setDone] = useState(false);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      // 不支援 clipboard API 時的備案
      const ta = document.createElement('textarea');
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      ta.remove();
    }
    setDone(true);
    setTimeout(() => setDone(false), 1500);
  };
  return <button onClick={copy} disabled={!text}>{done ? '✓ 已複製' : label}</button>;
}
