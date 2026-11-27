"use strict";

const pages = {market:"Tổng quan Watchlist", watchlist:"Quản lý Watchlist", stock:"Phân tích cổ phiếu",
  signals:"Trung tâm tín hiệu", backtest:"Backtesting", paper:"Paper Trading", financial:"Tài chính doanh nghiệp",
  analyst:"Tin tức và định giá", telegram:"Telegram Preview"};
const $ = id => document.getElementById(id);
const ui = {days:null, symbol:"", account:"practice", view:"", request:0, financialMock:false, stockSource:"MOCK"};
const indicators = {ema20:["EMA20","#5db5ff"],ema50:["EMA50","#da94ff"],
  resistance20_vnd:["High20","#ffbe73"],support20_vnd:["Low20","#a0a9c9"],
  volume_ma20_shares:["Volume MA20","#bfaaff"],signal:["Tín hiệu","#ffd079"]};
const visible = new Set(Object.keys(indicators));
const fmt = (value, decimals=0) => value == null ? "—" : value.toLocaleString("vi-VN",
  {minimumFractionDigits:decimals,maximumFractionDigits:decimals});
const pct = value => value == null ? "—" : fmt(value,2)+"%";
const date = value => value ? value.slice(0,10).split("-").reverse().join("/") : "—";
const time = value => value ? new Date(value).toLocaleString("vi-VN",{timeZone:"Asia/Ho_Chi_Minh"}) : "—";
const state = value => value > 0 ? "up" : value < 0 ? "down" : "";
function el(tag, text, klass) {
  const node = document.createElement(tag);
  if(text != null) node.textContent = text;
  if(klass) node.className = klass;
  return node;
}
function add(parent,...children){parent.append(...children);return parent;}
function panel(title,...children){return add(el("article",null,"panel"),el("h2",title),...children);}
function badge(text){return el("span",text,"status");}
function card(title,value,klass){return add(el("div",null,"metric"),el("span",title),el("strong",value,klass));}
function cards(values){return add(el("div",null,"cards"),...values.map(row=>card(...row)));}
function table(headers, rows){
  const grid = el("table");
  const head = add(el("tr"),...headers.map(key=>el("th",key)));
  add(grid,add(el("thead"),head),add(el("tbody"),...rows.map(row=>add(el("tr"),...row.map(value=>
    add(el("td"),value instanceof Node ? value : document.createTextNode(value ?? "—")))))));
  return rows.length ? add(el("div",null,"scroll"),grid) : el("p","Chưa có dữ liệu.");
}
function select(label, options, value, change){
  const input=el("select");
  for(const [key,name] of options){const option=el("option",name);option.value=key;input.append(option);}
  input.value=value;
  input.addEventListener("change",()=>change(input.value));
  return add(el("label",label),input);
}
function input(label,value="",type="text"){
  const node=el("input");node.value=value;node.type=type;
  return [add(el("label",label),node),node];
}
function button(label, action){
  const result=el("button",label);result.type="button";
  result.addEventListener("click", action);return result;
}
async function api(name, query={}){
  const r=await fetch("/api/"+name+"?"+new URLSearchParams(query));
  const data=await r.json();
  if(!r.ok) throw new Error(data.error);
  return data;
}
async function post(name,payload){
  const r=await fetch("/api/"+name,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(payload)});
  const data=await r.json();if(!r.ok)throw new Error(data.error);return data;
}
function controls(...nodes){return add(el("div",null,"controls"),...nodes);}
const enabled = entries => entries.filter(row=>row.enabled);
const symbols = entries => [...new Set(enabled(entries).map(row=>row.symbol))].sort();
const groupName = (key,groups) => groups[key] || key || "—";
const windowControl = (values,callback) => select("Khoảng thời gian",values.map(x=>[x,x+" ngày"]),
  ui.days,callback);
const symbolControl = (entries,callback) => select("Mã cổ phiếu",
  symbols(entries).map(x=>[x,x]),ui.symbol,callback);
function market(meta,watch){
  const rows=meta.rows, valid=rows.filter(x=>x.data_status==="MOCK"), changes=valid.map(x=>x.change_percent);
  const tops=valid.filter(x=>x.change_percent!==0).sort((a,b)=>Math.abs(b.change_percent)-Math.abs(a.change_percent)).slice(0,5);
  const grouped=new Map();
  for(const row of rows){if(!grouped.has(row.group))grouped.set(row.group,[]);grouped.get(row.group).push(row);}
  return [
    cards([["Đang theo dõi",rows.length],["Có dữ liệu",valid.length],["Thiếu dữ liệu",rows.length-valid.length,"warning"],
      ["Tăng",changes.filter(x=>x>0).length,"up"],["Giảm",changes.filter(x=>x<0).length,"down"],
      ["Đi ngang",changes.filter(x=>x===0).length]]),
    add(el("div",null,"grid"),panel("Biến động đáng chú ý",table(["Mã","Biến động"],
      tops.map(x=>[x.symbol,el("span",pct(x.change_percent),state(x.change_percent))]))),
    panel("Phiên tham chiếu HOSE",el("p","Phiên đã đóng gần nhất · "+date(meta.latest)),
      el("p","Cửa sổ · "+date(meta.start)+" – "+date(meta.end)),el("p","Nguồn · fixture D1 MOCK · "+watch.source))),
    panel("Theo nhóm ngành",...[...grouped].map(([key,items])=>add(el("div"),el("h3",groupName(key,watch.groups)),
      table(["Mã","Sàn","Đóng cửa (VND)","Thay đổi","Cập nhật (VN)","Trạng thái"],items.map(x=>[
        x.symbol,x.exchange,fmt(x.latest_price_vnd),el("span",pct(x.change_percent),state(x.change_percent)),
        time(x.last_update),x.reason ? x.data_status+" · "+x.reason : x.data_status])))))
  ];
}
function management(watch, target){
  const [searchLabel,search]=input("Tìm mã");
  const [symbolLabel,symbol]=input("Mã mới");
  const [groupLabel,group]=input("Nhóm mới","other");
  let venue="HOSE", selected="";
  const flash=el("div",null,"flash"), listing=el("div"), confirmEdit=el("div");
  const edit=async payload=>{
    try{await post("watchlist",payload);await render();}
    catch(error){flash.textContent=error.message;}
  };
  function list(){
    const filtered=watch.entries.filter(row=>row.symbol.includes(search.value.trim().toUpperCase())
      && (!selected || row.group===selected));
    listing.replaceChildren(table(["Mã","Sàn","Nhóm","Theo dõi","Ưu tiên","Thao tác"],filtered.map(row=>{
      const fields={symbol:row.symbol,exchange:row.exchange};
      return [row.symbol,row.exchange,groupName(row.group,watch.groups),row.enabled?"Bật":"Tắt",row.priority,
        add(el("div",null,"controls"),button(row.enabled?"Tắt":"Bật",()=>edit({...fields,action:row.enabled?"disable":"enable"})),
          button("Đổi nhóm",()=>{
            const [label,name]=input("Mã nhóm ngành",row.group);
            confirmEdit.replaceChildren(controls(label,
              button("Lưu nhóm "+row.symbol,()=>edit({...fields,action:"move",group:name.value})),
              button("Hủy",()=>confirmEdit.replaceChildren())));
            name.focus();
          }),
          button("Xóa",()=>{
            const accept=button("Xác nhận xóa "+row.symbol,()=>edit({...fields,action:"remove",confirmed:true}));
            confirmEdit.replaceChildren(controls(el("p","Xóa "+row.symbol+" khỏi Watchlist?"),accept,
              button("Hủy",()=>confirmEdit.replaceChildren())));
            accept.focus();
          }))];
    })));
  }
  search.addEventListener("input",list);list();
  target.append(panel("Danh sách · "+watch.source,
    controls(searchLabel,select("Nhóm ngành",[["","Tất cả"],...[...new Set(watch.entries.map(x=>x.group))]
      .filter(Boolean).map(key=>[key,groupName(key,watch.groups)])],"",x=>{selected=x;list();})),
    controls(symbolLabel,select("Sàn",["HOSE","HNX","UPCOM"].map(x=>[x,x]),venue,x=>venue=x),groupLabel,
      button("Thêm mã",()=>edit({action:"add",symbol:symbol.value,exchange:venue,group:group.value}))),confirmEdit,flash,listing));
}
function chart(points, kind, lineKey, label){
  const canvas=el("canvas");canvas.setAttribute("aria-label",label);canvas.setAttribute("role","img");canvas.tabIndex=0;
  const tip=el("p","Di chuyển chuột hoặc dùng phím ← → để xem từng điểm.","tooltip");
  const wrapper=add(el("div"),canvas,tip);let active=-1;
  function paint(){
    if(!canvas.isConnected || !points.length)return;
    const w=canvas.clientWidth,h=canvas.clientHeight,dpr=window.devicePixelRatio||1;
    canvas.width=w*dpr;canvas.height=h*dpr;
    const ctx=canvas.getContext("2d");ctx.scale(dpr,dpr);ctx.font="12px Segoe UI";
    const left=65,right=w-14,base=h-30,top=15;
    const priceBottom=kind==="stock"?h*.68:base;
    const values=kind==="stock"?points.flatMap(x=>[x.bar.low_vnd,x.bar.high_vnd,
      ...Object.keys(indicators).filter(k=>k!=="volume_ma20_shares"&&visible.has(k)).map(k=>x[k])])
      .filter(Number.isFinite):points.map(x=>x[lineKey]).filter(Number.isFinite);
    if(!values.length){ctx.fillStyle="#9fb0c5";ctx.fillText("Chưa có dữ liệu",left,top+12);return;}
    const min=Math.min(...values),max=Math.max(...values);
    const sample=Math.max(...points.flatMap(x=>kind==="stock"?[x.bar.volume_shares,x.volume_ma20_shares||0]:[0]),1);
    const x=i=>left+(i+.5)*(right-left)/points.length;
    const y=v=>priceBottom-((v-min)/(max-min||1))*(priceBottom-top-10);
    const vy=v=>base-v/sample*(base-priceBottom-20);
    for(let i=0;i<5;i++){
      const v=min+(max-min)*i/4, yy=y(v);
      ctx.strokeStyle="#273b50";ctx.beginPath();ctx.moveTo(left,yy);ctx.lineTo(right,yy);ctx.stroke();
      ctx.fillStyle="#a9bed5";ctx.fillText(fmt(v,lineKey==="drawdown_pct"?2:0),3,yy+4);
    }
    function line(key,color,axis){
      ctx.strokeStyle=color;ctx.lineWidth=1.5;ctx.beginPath();let started=false;
      points.forEach((p,i)=>{const v=p[key];if(!Number.isFinite(v)){started=false;return;}
        if(started)ctx.lineTo(x(i),axis(v));else ctx.moveTo(x(i),axis(v));started=true;});
      ctx.stroke();
      if(points.length===1&&Number.isFinite(points[0][key])){ctx.fillStyle=color;ctx.fillRect(x(0)-2,axis(points[0][key])-2,4,4);}
    }
    if(kind==="stock"){
      const width=Math.max(2,Math.min(12,(right-left)/points.length*.65));
      points.forEach(({bar,signal},i)=>{
        const xx=x(i),grow=bar.close_vnd>=bar.open_vnd, color=grow?"#54d9ad":"#ff8997";
        ctx.strokeStyle=color;ctx.fillStyle=color;ctx.beginPath();ctx.moveTo(xx,y(bar.high_vnd));
        ctx.lineTo(xx,y(bar.low_vnd));ctx.stroke();
        ctx.fillRect(xx-width/2,Math.min(y(bar.open_vnd),y(bar.close_vnd)),width,Math.max(1,Math.abs(y(bar.close_vnd)-y(bar.open_vnd))));
        ctx.globalAlpha=.55;ctx.fillRect(xx-width/2,vy(bar.volume_shares),width,base-vy(bar.volume_shares));ctx.globalAlpha=1;
        if(visible.has("signal")&&signal&&signal.kind!=="WATCH"){
          ctx.fillStyle="#ffd079";ctx.fillText(signal.kind==="BUY_SETUP"?"▲":"▼",xx-6,y(bar.close_vnd)-7);
        }
      });
      Object.entries(indicators).forEach(([key,[,color]])=>{
        if(key!=="signal"&&visible.has(key))line(key,color,key==="volume_ma20_shares"?vy:y);
      });
    } else line(lineKey,lineKey==="drawdown_pct"?"#ff8997":"#64aaff",y);
    const step=Math.max(1,Math.ceil(points.length/5));
    for(let i=0;i<points.length;i+=step){
      ctx.fillStyle="#a9bed5";ctx.fillText(kind==="stock"?date(points[i].bar.session_date).slice(0,5):
        new Intl.DateTimeFormat("vi-VN",{day:"2-digit",month:"2-digit",timeZone:"Asia/Ho_Chi_Minh"}).format(new Date(points[i].at)),
        Math.min(right-29,x(i)-12),h-8);
    }
    if(active>=0){ctx.strokeStyle="#f1f6ff";ctx.beginPath();ctx.moveTo(x(active),top);ctx.lineTo(x(active),base);ctx.stroke();}
  }
  function inspect(i){
    active=Math.min(points.length-1,Math.max(0,i));if(active<0)return;
    const p=points[active];
    tip.textContent=kind==="stock"?date(p.bar.session_date)+" · O "+fmt(p.bar.open_vnd)+" · H "+fmt(p.bar.high_vnd)
      +" · L "+fmt(p.bar.low_vnd)+" · C "+fmt(p.bar.close_vnd)+" · KL "+fmt(p.bar.volume_shares)
      :time(p.at)+" · "+(lineKey==="drawdown_pct"?pct(p[lineKey]):fmt(p[lineKey])+" VND");
    paint();
  }
  canvas.addEventListener("pointermove",e=>inspect(Math.floor((e.offsetX-65)/(canvas.clientWidth-79)*points.length)));
  canvas.addEventListener("keydown",e=>{if(["ArrowLeft","ArrowRight"].includes(e.key)){
    e.preventDefault();inspect(active+(e.key==="ArrowRight"?1:-1));}});
  let observer;
  requestAnimationFrame(()=>{if(canvas.isConnected){paint();observer=new ResizeObserver(paint);observer.observe(canvas);}});
  canvas.disconnectChart=()=>observer?.disconnect();
  return {wrapper,paint};
}
function stock(report){
  const content=[el("p",report.symbol+" · "+report.exchange+" · "+report.source+" · "+report.status),el("p",
    "Khoảng "+date(report.window_start)+" – "+date(report.window_end)+" · Cập nhật "+time(report.as_of))];
  if(!report.points?.length){
    if(report.mode==="LIVE"&&report.latest){
      content.push(el("p","Đóng cửa đã xác minh gần nhất · "+fmt(report.latest.bar.close_vnd)+" VND · "
        +date(report.latest_available_session)+" · Thu thập "+time(report.retrieved_at)));
    }
    return [panel("Dữ liệu cổ phiếu",...content,el("p",report.reason||"NO_DATA","warning"))];
  }
  const latest=report.latest, signal=report.latest_signal;
  content.push(el("p","Dataset · "+report.dataset_id+" · Phiên đóng "+date(report.latest_closed_session)));
  if(report.mode==="LIVE")content.push(el("p","Cơ sở giá · "+report.price_basis+" · Thu thập "+time(report.retrieved_at)
    +" · Phiên dữ liệu "+date(report.latest_available_session)+" · Độ mới "+report.freshness));
  const graph=chart(report.points,"stock",null,"Biểu đồ nến và chỉ báo");
  const options=el("fieldset");options.append(el("legend","Chỉ báo"));
  Object.entries(indicators).forEach(([key,[label,color]])=>{
    const checkbox=el("input");checkbox.type="checkbox";checkbox.checked=visible.has(key);
    checkbox.addEventListener("change",()=>{if(checkbox.checked)visible.add(key);else visible.delete(key);graph.paint();});
    const legend=el("label",label);legend.append(checkbox);legend.title=color;options.append(legend);
  });
  return [panel("Phân tích D1",...content),cards([["Đóng cửa (VND)",fmt(latest.bar.close_vnd)],
    ["Biến động kỳ",pct(report.window_summary?.change_percent),state(report.window_summary?.change_percent)],
    ["Xu hướng",({UP:"Tăng",DOWN:"Giảm",SIDEWAYS:"Đi ngang"})[latest.trend]||"—"],
    ["Volume Ratio",fmt(latest.volume_ratio,2)],["Hỗ trợ",fmt(latest.support20_vnd)],["Kháng cự",fmt(latest.resistance20_vnd)]]),
    panel("Nến và khối lượng · "+report.mode,options,graph.wrapper),
    panel(report.mode==="MOCK"?"Tín hiệu mô phỏng":"Điều kiện theo quy tắc kỹ thuật",badge(signal?.kind||report.status),
      el("p","Chiến lược · "+report.rule_version),
      ...((signal?.reasons||[]).map(code=>el("p",code+" · "+(report.reasons[code]||code)))))];
}
function signalCenter(meta,watch,target){
  const rows=el("div");let symbol="",group="",kind="";
  function filter(){
    const selected=meta.signals.filter(r=>(!symbol||r.symbol===symbol)&&(!group||r.group===group)&&(!kind||r.kind===kind))
      .sort((a,b)=>b.available_at.localeCompare(a.available_at));
    rows.replaceChildren(table(["Mã","Nhóm","Tín hiệu","Thời điểm (VN)","Lý do","Phiên bản","Nguồn"],
      selected.map(r=>[r.symbol,groupName(r.group,watch.groups),r.kind,time(r.available_at),
        r.reasons.map(code=>meta.reasons[code]||code).join(" · "),r.rule_version,r.source])));
  }
  const opt=values=>[["","Tất cả"],...values.map(x=>[x,x])];
  const groups=[...new Set(enabled(watch.entries).map(row=>row.group))].filter(Boolean).sort();
  filter();target.append(panel("Tín hiệu thử nghiệm · MOCK",
    controls(select("Mã",opt(symbols(watch.entries)),symbol,x=>{symbol=x;filter();}),
      select("Nhóm ngành",[["","Tất cả"],...groups.map(key=>[key,groupName(key,watch.groups)])],
        group,x=>{group=x;filter();}),
      select("Trạng thái",opt(["WATCH","BUY_SETUP","SELL_WARNING"]),kind,x=>{kind=x;filter();})),rows));
}
function records(headers, rows, keys){
  return table(headers,(rows||[]).map(r=>keys.map(key=>key.endsWith("_at") ? time(r[key]) : r[key])));
}
function backtest(report){
  const m=report.metrics;
  return [panel("Mô phỏng Backtest",badge(report.source+" · "+report.data_status),
    el("p",report.strategy_version+" · "+date(report.analysis_window.start)+" – "+time(report.analysis_window.as_of))),
    cards([["Vốn đầu kỳ (VND)",fmt(m.initial_capital_vnd)],["Vốn cuối kỳ (VND)",fmt(m.final_equity_vnd)],
      ["Lợi suất",pct(m.total_return_pct)],["Drawdown tối đa",pct(m.max_drawdown_pct)],
      ["Tỷ lệ thắng",pct(m.win_rate_pct)],["Profit Factor",fmt(m.profit_factor,2)],
      ["Chi phí (VND)",fmt(m.total_transaction_costs_vnd)],["Benchmark cuối kỳ",pct(m.buy_and_hold_return_pct)]]),
    add(el("div",null,"grid"),panel("Equity (VND)",chart(report.equity_curve,"line","equity_vnd","Equity").wrapper),
      panel("Drawdown (%)",chart(m.drawdown_curve,"line","drawdown_pct","Drawdown").wrapper)),
    panel("Giao dịch mô phỏng",records(["Mã","Chiều","Khớp (VN)","Số CP","Giá (VND)"],report.executions,
      ["instrument","side","executed_at","shares","fill_vnd"])),
    panel("Mã bị loại",records(["Mã","Sàn","Trạng thái","Lý do"],report.excluded_instruments,
      ["symbol","exchange","status","reason"]))];
}
function paper(result){
  const r=result.report;
  if(result.status==="NO_DATA")return [panel("Tài khoản mô phỏng · "+result.account,
    badge("NO_DATA"),el("p","Chưa tìm thấy tài khoản trong SQLite mô phỏng."))];
  if(!r)return [panel("Tài khoản mô phỏng · "+result.account,el("p","Tiền mặt: "+fmt(result.configuration.rules.initial_cash_vnd)+" VND"),
    el("p","Chưa có lần chạy mô phỏng."))];
  return [panel(result.account+" · MOCK",el("p",r.strategy_version+" · "+time(r.analysis_window.as_of))),
    cards([["Tiền mặt ảo (VND)",fmt(r.portfolio.cash_vnd)],["Equity (VND)",fmt(r.portfolio.equity_vnd)]]),
    panel("Vị thế mở",table(["Mã","Chi tiết"],Object.entries(r.portfolio.positions).map(([key,data])=>
      [key,JSON.stringify(data)]))),
    panel("Vị thế đã đóng",records(["Mã","Khớp (VN)","Số CP","Lãi/lỗ (VND)"],r.closed_positions,
      ["instrument","executed_at","shares","realized_pnl_vnd"])),
    panel("Lệnh mô phỏng",records(["Mã","Chiều","Trạng thái","Lý do"],[...r.orders,...r.open_orders],
      ["instrument","side","status","error"])),
    panel("Khớp mô phỏng",records(["Mã","Chiều","Khớp (VN)","Giá (VND)"],r.executions,
      ["instrument","side","executed_at","fill_vnd"])),
    panel("Lịch sử danh mục",chart(r.equity_curve,"line","equity_vnd","Lịch sử danh mục").wrapper)];
}
function notice(html){
  const parsed=new DOMParser().parseFromString(html,"text/html");
  const result=el("div",null,"notice");
  for(const node of parsed.body.childNodes){
    if(node.nodeType===3)result.append(document.createTextNode(node.textContent));
    else if(node.nodeName==="B")result.append(el("strong",node.textContent));
    else result.append(document.createTextNode(node.textContent));
  }
  return result;
}
function reportLink(source, label) {
  if (!/^https:\/\//.test(source || "")) return source || "—";
  const link=el("a",label);link.href=source;link.target="_blank";link.rel="noopener noreferrer";return link;
}
function financial(report){
  const docs = entries => table(["Tài liệu","Công bố (VN)","Kỳ","Phạm vi","Trạng thái","Nguồn"],
    entries.map(doc=>[doc.title,doc.publication_precision==="date"?date(doc.published_at):time(doc.published_at),
      date(doc.period_end),doc.scope,doc.status,
      reportLink(doc.url,"Tài liệu gốc")]));
  const facts = report.indicators.map(r=>[r.code,date(r.period),r.scope,
    r.value == null ? "—" : fmt(Number(r.value),r.unit==="%"?2:0)+" "+r.unit,
    r.status,reportLink(r.source,r.locator)]);
  const technical=report.analysis.technical_reference;
  return [
    panel(report.symbol+" · "+report.exchange,badge(report.status),
      el("p","Adapter · "+report.adapter+" · as_of "+time(report.as_of))),
    panel("Báo cáo tài chính và kết quả kinh doanh",docs(report.financial)),
    panel("Chỉ tiêu tài chính",table(["Chỉ tiêu","Kỳ","Phạm vi","Giá trị","Trạng thái","Vị trí"],facts)),
    panel("Tin và công bố doanh nghiệp",el("p",report.window.map(date).join(" – ")),docs(report.recent)),
    panel("Phân tích theo quy tắc",el("p",report.analysis.interpretation),
      ...report.analysis.risks.map(risk=>el("p",risk,"warning")),
      ...[...report.analysis.positive,...report.analysis.negative].map(row=>
        el("p",row.code+" · "+fmt(Number(row.value),2)+"%",state(Number(row.value)))),
      el("p",technical ? "Kỹ thuật · "+technical.source+" · "+(technical.latest_signal?.kind || technical.status)
        : "Kỹ thuật · chưa có kết quả thật đủ điều kiện")),
    panel("Tham chiếu nguồn",...(report.financial.map(doc=>el("p",
      (doc.attribution || doc.title)+" · SHA-256 "+doc.hash)))),
    panel("Telegram Preview · Tài chính",notice(report.telegram_preview))
  ];
}
function analyst(report){
  const labels={summary:"Tóm tắt",technical:"Kỹ thuật",valuation:"Định giá",financial:"Tài chính",news:"Tin tức",
    context:"Bối cảnh",positive:"Yếu tố tích cực",negative:"Yếu tố tiêu cực",risks:"Rủi ro",
    watch:"Điều kiện quan sát",bull:"Kịch bản tích cực",neutral:"Kịch bản trung tính",bear:"Kịch bản tiêu cực"};
  const [questionLabel, question]=input("Câu hỏi về "+report.symbol);
  question.maxLength=300;
  const response=el("div");
  const priority=el("div");
  const research=button("So độ phủ Watchlist",async()=>{
    research.disabled=true;
    try{
      const result=await api("analyst",{research:"1",days:ui.days,as_of:report.as_of});
      priority.replaceChildren(el("p","Điểm đếm các lớp có bằng chứng"),table(
        ["Mã","Tin đã đọc","Tài chính","P/E đủ đầu vào","Điểm"],
        result.rows.map(row=>[row.symbol,row.verified_news,row.financial?"Có":"—",
          row.valuation_complete?"Có":"—",row.score])));
    }catch(error){priority.replaceChildren(el("p",error.message,"warning"));}
    finally{research.disabled=false;}
  });
  const ask=button("Trả lời từ dữ liệu cục bộ",async()=>{
    ask.disabled=true;
    try{
      const result=await api("analyst",{symbol:report.symbol,days:ui.days,as_of:report.as_of,question:question.value});
      response.replaceChildren(el("h3","Dữ kiện"),...result.facts.map(line=>el("p",line)),
        el("h3","Suy luận"),el("p",result.inference),
        el("h3","Kịch bản và điều kiện"),...result.scenarios.map(line=>el("p",line)),
        ...result.references.map(url=>add(el("p"),reportLink(url,url))));
    }catch(error){response.replaceChildren(el("p",error.message,"warning"));}
    finally{ask.disabled=false;}
  });
  return [
    panel("Độ phủ dữ liệu · "+report.symbol,el("p",time(report.as_of)),
      table(["Lớp dữ liệu","Trạng thái"],Object.entries(report.data_completeness))),
    panel("Tin đã thu thập",...report.news.map(row=>add(el("article"),el("h3",row.title),
      el("p",row.summary||"Chưa có tóm tắt nội dung đã rà soát."),
      el("p",time(row.published_at)+" · "+row.verification_status+" · "+row.potential_impact),
      el("p",row.evidence_reference.anchor?"Cụm từ đối chiếu · "+row.evidence_reference.anchor:null),
      reportLink(row.url,"Nguồn công bố"),el("p",row.attribution)))),
    panel("Định giá",table(["Chỉ tiêu","Giá trị","Trạng thái"],report.valuation.metrics.map(m=>[m.code,m.value,m.status]))),
    panel("Bối cảnh thị trường · Độ phủ một phần",table(["Chỉ tiêu","Giá trị","Trạng thái","Nguồn"],
      report.market_context.rows.map(row=>[row.code,row.value,row.status,reportLink(row.url,"Nguồn tham chiếu")]))),
    panel("Hỏi đáp cổ phiếu",controls(questionLabel,ask),response),
    panel("Ưu tiên rà soát",research,priority),
    panel("AI Analyst · "+report.mode,...Object.entries(report.analysis).map(([k,v])=>
      add(el("div"),el("h3",labels[k]||k),el("p",v)))),
    panel("Nguồn tham chiếu",...report.source_refs.map(url=>add(el("p"),reportLink(url,url)))),
    panel("Trạng thái AI", ...[
      ["Nhà cung cấp", report.ai_usage.selected_provider ?? report.ai_usage.provider],
      ["Model", report.ai_usage.model],
      ["Free Tier", report.ai_usage.free_tier],
      ["Kết nối gần nhất trong ngày", report.ai_usage.connection],
      ["Lượt đã dùng / còn lại (cục bộ)", (report.ai_usage.attempts_today ?? "—") + " / " + (report.ai_usage.quota_remaining ?? "—")],
      ["Token hôm nay", report.ai_usage.tokens_today],
      ["Cache", report.ai_usage.cache],
      ["Cache hit hôm nay", report.ai_usage.cache_hits_today],
      ["Reset quota giờ Việt Nam", report.ai_usage.quota_reset_vietnam ? localTime(report.ai_usage.quota_reset_vietnam) : null],
      ["Quyền dữ liệu", report.ai_usage.data_permission],
      ["Phân tích thành công gần nhất", report.ai_usage.last_successful_analysis],
      ["Dự phòng USD", report.ai_usage.reserved_usd],
    ].filter(([, value]) => value != null).map(([label, value]) => el("p", label + ": " + value))),
    panel("Telegram Preview",notice(report.telegram_preview))
  ];
}
async function render(){
  const page=location.hash.slice(1);ui.view=Object.hasOwn(pages,page)?page:"market";
  const current=++ui.request, screen=ui.view;
  document.querySelectorAll("nav a").forEach(a=>a.hash==="#"+screen?a.setAttribute("aria-current","page"):a.removeAttribute("aria-current"));
  $("title").textContent=pages[screen];
  for(const canvas of $("view").querySelectorAll("canvas"))canvas.disconnectChart?.();
  $("controls").replaceChildren();$("view").replaceChildren(el("p","Đang tải…"));
  try{
    const watch=await api("watchlist"), meta=await api("overview",{
      ...(ui.days?{days:Math.min(ui.days,30)}:{}),
      ...(screen==="stock"&&ui.stockSource==="LIVE"?{metadata_only:"1"}:{})
    });
    if(current!==ui.request)return;
    ui.days ||= meta.days;
    if(!symbols(watch.entries).includes(ui.symbol))ui.symbol=symbols(watch.entries).find(x=>x==="FPT")||symbols(watch.entries)[0]||"";
    document.querySelector(".badges span").textContent="MOCK";
    $("contract").textContent=meta.contract;$("stamp").textContent="Giờ Việt Nam · "+time(meta.now)+" · Nguồn D1 MOCK";
    const target=$("view");target.replaceChildren();
    const changeDays=x=>{ui.days=Number(x);render();};
    const changeSymbol=x=>{ui.symbol=x;render();};
    if(["market","signals","telegram"].includes(screen)&&ui.days===90)ui.days=30;
    if(screen==="market"||screen==="signals"||screen==="telegram"){
      $("controls").append(windowControl([7,14,30],changeDays),button("Làm mới",render));
    }
    if(screen==="market")target.append(...market(meta,watch));
    if(screen==="watchlist")management(watch,target);
    if(screen==="signals")signalCenter(meta,watch,target);
    if(screen==="stock"){
      $("controls").append(symbolControl(watch.entries,changeSymbol),windowControl([7,14,30,90],changeDays),
        select("Nguồn dữ liệu",[["MOCK","MOCK"],["LIVE","LIVE · DNSE"]],ui.stockSource,
          value=>{ui.stockSource=value;render();}));
      if(!ui.symbol){target.append(el("p","Watchlist chưa có mã đang bật."));return;}
      const report=await api("stock",{symbol:ui.symbol,days:ui.days,as_of:meta.now,source:ui.stockSource});
      if(current===ui.request && ui.stockSource==="LIVE"){
        document.querySelector(".badges span").textContent="LIVE · DNSE";
        $("stamp").textContent="Giờ Việt Nam · "+time(meta.now)+" · Nguồn D1 DNSE";
      }
      if(current===ui.request)target.append(...stock(report));
    }
    if(screen==="analyst"){
      if(ui.days===90)ui.days=30;
      $("controls").append(symbolControl(watch.entries,changeSymbol),windowControl([7,14,30],changeDays));
      if(!ui.symbol){target.append(el("p","Watchlist chưa có mã đang bật."));return;}
      const result=await api("analyst",{symbol:ui.symbol,days:ui.days,as_of:meta.now});
      if(current===ui.request)target.append(...analyst(result));
    }
    if(screen==="financial"){
      if(ui.days===90)ui.days=30;
      $("controls").append(symbolControl(watch.entries,changeSymbol),windowControl([7,14,30],changeDays),
        select("Nguồn tài chính",[["public","Công bố đã lưu"],["mock","Fixture MOCK"]],
          ui.financialMock?"mock":"public",value=>{ui.financialMock=value==="mock";render();}));
      if(!ui.symbol){target.append(el("p","Watchlist chưa có mã đang bật."));return;}
      const result=await api("financial",{symbol:ui.symbol,days:ui.days,as_of:meta.now,mock:ui.financialMock?"1":"0"});
      if(current===ui.request)target.append(...financial(result));
    }
    if(screen==="backtest"){
      let selected="";
      const form=select("Phạm vi mã",[["","Watchlist"],...symbols(watch.entries).map(x=>[x,x])],selected,x=>selected=x);
      const days=windowControl([7,14,30,90],x=>{ui.days=Number(x);});
      const results=el("div");
      const run=button("Chạy backtest MOCK",async()=>{
        run.disabled=true;results.replaceChildren(el("p","Đang chạy mô phỏng…"));
        try{const report=await post("backtest",{symbol:selected,days:ui.days});results.replaceChildren(...backtest(report));}
        catch(error){results.replaceChildren(el("p",error.message,"warning"));}
        finally{run.disabled=false;}
      });
      $("controls").append(form,days,run);target.append(results);
      try{const report=await api("backtest");if(!run.disabled&&!results.hasChildNodes())
        results.append(...(report ? backtest(report) : [el("p","Chưa có backtest đã lưu. Chọn Chạy backtest MOCK.")]));}
      catch(error){if(!run.disabled&&!results.hasChildNodes())results.append(el("p",error.message));}
    }
    if(screen==="paper"){
      const [label,account]=input("Tài khoản mô phỏng",ui.account);
      $("controls").append(label,button("Xem tài khoản",()=>{ui.account=account.value.trim();render();}));
      const result=await api("paper",{account:ui.account});
      if(current===ui.request)target.append(...paper(result));
    }
    if(screen==="telegram"){
      const result=await api("telegram",{days:ui.days,as_of:meta.now});
      if(current!==ui.request)return;
      $("controls").append(symbolControl(watch.entries,changeSymbol));
      const history=Object.entries(result.history);
      target.append(panel("Trạng thái cục bộ",el("p",result.config_status),
        el("p",result.accepted_test?"Telegram đã chấp nhận một tin thử trong lịch sử.":"Chưa có bản ghi tin thử được chấp nhận."),
        el("p","Chống trùng theo sự kiện và người nhận · unknown chặn gửi lại"),
        table(["Trạng thái gửi","Số lần"],history)),
        add(el("div",null,"grid"),panel("Watchlist",notice(result.watchlist)),panel("Market Overview",notice(result.market))));
      const photo=panel("Ảnh phân tích · MOCK",el("p","Chọn mã và tạo preview cục bộ."));
      const preview=button("Tạo ảnh xem trước",async()=>{
        preview.disabled=true;
        try{const path="/api/preview.png?"+new URLSearchParams({symbol:ui.symbol,days:ui.days,as_of:meta.now});
          const response=await fetch(path);
          if(!response.ok)throw new Error((await response.json()).error);
          if(current!==ui.request)return;
          const image=el("img",null,"preview");image.alt="Biểu đồ phân tích MOCK "+ui.symbol;
          const objectUrl=URL.createObjectURL(await response.blob());
          image.addEventListener("load",()=>URL.revokeObjectURL(objectUrl),{once:true});
          image.addEventListener("error",()=>URL.revokeObjectURL(objectUrl),{once:true});
          image.src=objectUrl;photo.querySelector("img")?.remove();photo.append(image);}
        catch(error){photo.querySelector("p").textContent=error.message;}
        finally{preview.disabled=false;}
      });
      if(ui.symbol)photo.append(preview);target.append(photo);
    }
  }catch(error){if(current===ui.request)$("view").replaceChildren(el("p",error.message,"warning"));}
}
const nav=document.querySelector("nav");
for(const [key,name] of Object.entries(pages)){const link=el("a",name);link.href="#"+key;nav.append(link);}
window.addEventListener("hashchange",render);
render();
