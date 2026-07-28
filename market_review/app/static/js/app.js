(() => {
  "use strict";

  document.querySelectorAll("[data-confirm]").forEach((element) => {
    element.addEventListener("click", (event) => {
      if (!window.confirm(element.dataset.confirm || "确认继续？")) event.preventDefault();
    });
  });

  document.querySelectorAll("[data-copy-target]").forEach((button) => {
    button.addEventListener("click", async () => {
      const target = document.getElementById(button.dataset.copyTarget || "");
      const value = target?.textContent?.trim();
      if (!value) return;
      try {
        await navigator.clipboard.writeText(value);
        const previous = button.textContent;
        button.textContent = "Copied";
        window.setTimeout(() => { button.textContent = previous; }, 1400);
      } catch (_) {
        window.prompt("Copy this command:", value);
      }
    });
  });

  const number = (value) => {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  };
  const bar = (item) => {
    if (Array.isArray(item)) return { open: number(item[1]), close: number(item[2]), low: number(item[3]), high: number(item[4]) };
    if (!item || typeof item !== "object") return null;
    return { open: number(item.open), close: number(item.close), low: number(item.low), high: number(item.high) };
  };
  document.querySelectorAll("canvas.candlestick").forEach((canvas) => {
    let values;
    try { values = JSON.parse(canvas.dataset.ohlcv || "[]").map(bar).filter((item) => item && [item.open,item.close,item.low,item.high].every((x) => x !== null)); } catch (_) { return; }
    if (!values.length) return;
    const context = canvas.getContext("2d"); const width = canvas.width; const height = canvas.height; const pad = { left: 12, right: 12, top: 14, bottom: 20 };
    const min = Math.min(...values.map((item) => item.low)); const max = Math.max(...values.map((item) => item.high)); const scale = (value) => pad.top + ((max - value) / (max - min || 1)) * (height - pad.top - pad.bottom);
    context.clearRect(0, 0, width, height); context.fillStyle = "#f9fbff"; context.fillRect(0,0,width,height);
    context.strokeStyle = "#dce3ee"; context.lineWidth = 1; for (let i=0;i<4;i+=1) { const y = pad.top + i * (height-pad.top-pad.bottom)/3; context.beginPath(); context.moveTo(pad.left,y); context.lineTo(width-pad.right,y); context.stroke(); }
    const step = (width-pad.left-pad.right)/values.length; const body = Math.max(2,step*.58);
    values.forEach((item,index) => { const x = pad.left + step*index + step/2; const rising = item.close >= item.open; context.strokeStyle = context.fillStyle = rising ? "#d94343" : "#198c62"; context.beginPath(); context.moveTo(x,scale(item.high)); context.lineTo(x,scale(item.low)); context.stroke(); const top = scale(Math.max(item.open,item.close)); const bottom = scale(Math.min(item.open,item.close)); context.fillRect(x-body/2,top,body,Math.max(1,bottom-top)); });
  });

  document.querySelectorAll(".bar-trend[data-costs]").forEach((container) => {
    let values; try { values = JSON.parse(container.dataset.costs || "[]"); } catch (_) { return; }
    if (!values.length) return; const max = Math.max(...values.map((entry) => number(entry.cost_cny) || 0), 0.01); container.textContent = "";
    values.forEach((entry) => { const amount = number(entry.cost_cny) || 0; const node = document.createElement("div"); node.className = "bar"; node.style.height = `${Math.max(4, amount / max * 120)}px`; node.innerHTML = `<span>¥${amount.toFixed(3)}</span><small>${String(entry.date).slice(5)}</small>`; container.appendChild(node); });
  });
})();
