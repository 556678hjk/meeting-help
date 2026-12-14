'use strict';

async function ask() {
  const msg = document.getElementById('msg');
  try {
    const s = await navigator.mediaDevices.getUserMedia({ audio: true });
    s.getTracks().forEach((t) => t.stop());
    msg.innerHTML = '✅ 完成！可以關閉這個分頁，回到 Meet 按「開始錄音」。';
  } catch {
    msg.innerHTML = '❌ 沒有取得權限。請按網址列左邊的圖示，把「麥克風」改成允許，再按一次上面的按鈕。';
  }
}

document.getElementById('btn').onclick = ask;
ask();
