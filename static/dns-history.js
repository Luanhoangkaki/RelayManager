/* DNS Pool: lịch sử đổi VPS (chỉ đọc).
   Chỉ gửi GET tới các route lịch sử của DNS Pool; không ghi dữ liệu.
   Mọi giá trị từ server đều được escape trước khi chèn vào HTML. */
(()=>{'use strict';
const CATS=['block','exhausted','offline','paused','other'];
const CAT_LABEL={block:'Bị chặn (China Check)',exhausted:'Hết lưu lượng',offline:'VPS offline',paused:'Tạm dừng / thủ công',other:'Khác'};
const CAT_COL={block:'China Block',exhausted:'Hết lưu lượng',offline:'VPS offline',paused:'Tạm dừng',other:'Khác'};
const CAT_SHORT={block:'Chặn',exhausted:'Hết data',offline:'Offline',paused:'Dừng',other:'Khác'};
const STATUS={DONE:'Hoàn tất',CONFIRMED:'Đã xác nhận',ADDING:'Đang thêm',REMOVING:'Đang gỡ',CANCELLED:'Đã hủy',ERROR:'Lỗi'};
const FIRST_YEAR=2000;
const esc=v=>String(v==null?'':v).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[c]);
const pad=n=>String(n).padStart(2,'0');
const int=v=>{const n=Number(v);return Number.isFinite(n)?n:0};
const vnToday=()=>{const d=new Date(Date.now()+7*36e5);return{y:d.getUTCFullYear(),m:d.getUTCMonth()+1,d:d.getUTCDate()}};
const daysIn=(y,m)=>new Date(Date.UTC(y,m,0)).getUTCDate();
const fmtDay=s=>{const m=/^(\d{4})-(\d{2})-(\d{2})$/.exec(String(s||''));return m?`${m[3]}/${m[2]}/${m[1]}`:String(s||'')};
const S={id:null,name:'',year:0,month:0,day:'',reason:'',status:'',q:'',page:1,per:25,ctl:null,back:null,timer:0,labels:CAT_LABEL,fctl:null,flow:null,dayTotals:{}};
let R=null,E={};
const newFlow=()=>({key:'',state:'',data:null,msg:'',open:new Set()});
S.flow=newFlow();

function build(){
  if(R)return;
  const opts=o=>Object.entries(o).map(([k,v])=>`<option value="${esc(k)}">${esc(v)}</option>`).join('');
  R=document.createElement('div');R.className='dnsh-backdrop';R.hidden=true;
  R.innerHTML=`<div class="dnsh-dialog" role="dialog" aria-modal="true" aria-labelledby="dnshTitle" tabindex="-1">
  <header class="dnsh-head"><div class="dnsh-head-copy"><h3 id="dnshTitle">Lịch sử đổi VPS</h3><p class="dnsh-meta"></p></div>
  <div class="dnsh-head-actions"><a class="ui-btn ghost sm dnsh-csv" href="#" download>Xuất CSV</a><button type="button" class="dnsh-close" aria-label="Đóng">×</button></div></header>
  <div class="dnsh-filters">
    <label><span>Năm</span><select data-f="year"></select></label>
    <label><span>Tháng</span><select data-f="month"></select></label>
    <label><span>Ngày</span><select data-f="day"></select></label>
    <label><span>Lý do</span><select data-f="reason"><option value="">Tất cả</option>${opts(CAT_LABEL)}</select></label>
    <label><span>Trạng thái</span><select data-f="status"><option value="">Tất cả</option>${opts(STATUS)}</select></label>
    <label class="dnsh-search"><span>Tìm VPS / Local</span><input type="search" data-f="q" maxlength="80" placeholder="Tên VPS, ID hoặc Local" autocomplete="off"></label>
  </div>
  <div class="dnsh-main"><div class="dnsh-body" aria-live="polite"></div><div class="dnsh-overlay" hidden><span class="dnsh-spin" aria-hidden="true"></span>Đang tải…</div></div>
</div>`;
  document.body.appendChild(R);
  const q=s=>R.querySelector(s);
  E={dialog:q('.dnsh-dialog'),title:q('#dnshTitle'),meta:q('.dnsh-meta'),csv:q('.dnsh-csv'),year:q('[data-f=year]'),month:q('[data-f=month]'),day:q('[data-f=day]'),reason:q('[data-f=reason]'),status:q('[data-f=status]'),q:q('[data-f=q]'),body:q('.dnsh-body'),overlay:q('.dnsh-overlay')};
  R.addEventListener('click',onClick);
  R.addEventListener('keydown',onKey);
  E.year.addEventListener('change',()=>{const t=vnToday();S.year=int(E.year.value)||t.y;if(S.year===t.y&&S.month>t.m)S.month=t.m;S.day='';resetFlow();fillMonths();fillDays();reload()});
  E.month.addEventListener('change',()=>{S.month=int(E.month.value)||1;S.day='';resetFlow();fillDays();reload()});
  E.day.addEventListener('change',()=>{S.day=E.day.value;resetFlow();reload()});
  E.reason.addEventListener('change',()=>{S.reason=E.reason.value;reload()});
  E.status.addEventListener('change',()=>{S.status=E.status.value;reload()});
  E.q.addEventListener('input',()=>{clearTimeout(S.timer);S.timer=setTimeout(()=>{S.q=E.q.value.trim();reload()},300)});
}

function fillYears(){
  const t=vnToday(),years=(arguments[0]||[]).map(Number).filter(y=>y>=FIRST_YEAR&&y<=t.y);
  if(!years.length)for(let y=t.y;y>=FIRST_YEAR;y--)years.push(y);
  years.sort((a,b)=>b-a);
  E.year.innerHTML=years.map(y=>`<option value="${y}">${y}</option>`).join('');E.year.value=String(S.year);
}
function fillMonths(){
  const t=vnToday();let h='';
  for(let m=1;m<=12;m++){const fut=S.year===t.y&&m>t.m;h+=`<option value="${m}"${fut?' disabled':''}>Tháng ${pad(m)}</option>`}
  E.month.innerHTML=h;E.month.value=String(S.month);
}
function fillDays(){
  const t=vnToday(),n=daysIn(S.year,S.month),cur=S.year===t.y&&S.month===t.m;
  let h='<option value="">Cả tháng</option>';
  for(let d=1;d<=n;d++){const fut=cur&&d>t.d;h+=`<option value="${d}"${fut?' disabled':''}>${pad(d)}/${pad(S.month)}${fut?' · chưa đến':''}</option>`}
  E.day.innerHTML=h;E.day.value=String(S.day||'');
}

function params(withPage){
  const p=new URLSearchParams({year:S.year,month:S.month});
  if(S.day)p.set('day',S.day);if(S.reason)p.set('reason',S.reason);
  if(S.status)p.set('status',S.status);if(S.q)p.set('q',S.q);
  if(withPage){p.set('page',S.page);p.set('per_page',S.per)}
  return p.toString();
}
function errText(code,type){
  if(code===401||(code===200&&!type.includes('json')))return 'Phiên đăng nhập đã hết. Hãy tải lại trang và đăng nhập lại.';
  if(code===404)return 'Không tìm thấy DNS Pool, hoặc tính năng lịch sử chưa được bật.';
  if(code===400)return 'Bộ lọc không hợp lệ.';
  if(code===503)return 'Cơ sở dữ liệu tạm thời không đọc được. Vui lòng thử lại sau.';
  return `Không tải được lịch sử (HTTP ${code}).`;
}
function setLoading(on){
  E.overlay.hidden=!on;
  E.body.classList.toggle('is-loading',on);
  if(on)E.body.setAttribute('aria-busy','true');else E.body.removeAttribute('aria-busy');
}
function reload(){S.page=1;load()}
async function load(){
  if(S.ctl)S.ctl.abort();
  const ctl=S.ctl=new AbortController(),base=`/dns-pools/${encodeURIComponent(S.id)}/history`;
  E.csv.href=`${base}.csv?${params(false)}`;
  setLoading(true);
  try{
    const res=await fetch(`${base}.json?${params(true)}`,{credentials:'same-origin',cache:'no-store',headers:{Accept:'application/json'},signal:ctl.signal});
    const type=res.headers.get('content-type')||'',isJson=type.includes('json');
    let data=null;
    if(isJson){try{data=await res.json()}catch(_){data=null}}
    if(ctl!==S.ctl)return;
    if(!res.ok||!isJson||!data)throw new Error((data&&typeof data.message==='string'&&data.message)||errText(res.status,type));
    render(data);
  }catch(err){
    if((err&&err.name==='AbortError')||ctl!==S.ctl)return;
    const msg=err instanceof TypeError?'Mất kết nối tới panel. Thử lại sau.':(err&&err.message)||'Không tải được lịch sử.';
    E.body.innerHTML=`<div class="dnsh-error" role="alert"><p>${esc(msg)}</p><button type="button" class="ui-btn ghost sm" data-act="retry">Thử lại</button></div>`;
  }finally{
    if(ctl===S.ctl){setLoading(false);S.ctl=null}
  }
}

function render(d){
  S.labels=Object.assign({},CAT_LABEL,d.category_labels||{});
  const p=d.pool||{},mLabel=`${pad(d.month)}/${d.year}`,tLabel=fmtDay(d.today),rate=Number(d.block_rate||0).toFixed(1);
  fillYears(d.available_years||[]);fillMonths();fillDays();
  E.title.textContent=`Lịch sử đổi VPS · ${p.domain||S.name}`;
  const locals=(p.locals||[]).join(', ')||'Chưa cấu hình Local';
  E.meta.textContent=[p.group,locals,p.family==='AAAA'?'IPv6 (AAAA)':'IPv4 (A)','Giờ Việt Nam (UTC+7)'].filter(Boolean).join(' · ');
  const cards=[
    ['Tổng lần đổi · tháng',d.month_total,`Hoàn tất trong tháng ${mLabel}`,''],
    ['China Block · tháng',d.month_block,`${rate}% số lần đổi tháng ${mLabel}`,' is-block'],
    ['Tổng lần đổi · hôm nay',d.today_total,`Hoàn tất ngày ${tLabel}`,''],
    ['China Block · hôm nay',d.today_block,`IP VPS cũ không qua China Check`,' is-block'],
  ];
  let h=`<div class="dnsh-cards">${cards.map(([k,v,s,c])=>`<div class="dnsh-card${c}"><em>${esc(k)}</em><b>${esc(int(v))}</b><small>${esc(s)}</small></div>`).join('')}</div>`;
  h+=`<div class="dnsh-substats"><span>Tỷ lệ bị chặn <b>${esc(rate)}%</b></span><span>VPS bị chặn <b>${esc(int(d.blocked_vps))}</b><small>khác nhau, tháng ${esc(mLabel)}</small></span>${int(d.stale_excluded)>0?`<span>Đã bỏ qua <b>${esc(int(d.stale_excluded))}</b><small>bản ghi tạo trước Pool</small></span>`:''}</div>`;
  const notes=[d.ip_note||'Lịch sử không lưu IP cũ.','Bị chặn = IP của VPS cũ không qua China Check, không phải tên miền bị chặn.'];
  h+=`<ul class="dnsh-notes">${notes.map(n=>`<li>${esc(n)}</li>`).join('')}</ul>`;
  if(int(d.month_total)===0)h+=`<div class="dnsh-empty-month" role="status"><b>Chưa có lần đổi VPS hoàn tất nào trong tháng ${esc(mLabel)}.</b><small>Biểu đồ và bảng vẫn hiển thị đủ ngày; chọn tháng khác để xem lịch sử cũ hơn.</small></div>`;
  S.dayTotals={};(d.per_day||[]).forEach(x=>{S.dayTotals[int(x.day)]=int(x.total)});
  h+=chart(d)+'<div id="dnsh-flows"></div>'+daily(d)+table(d);
  const focus=focusedFlowButton();
  E.body.innerHTML=h;
  paintFlows(focus);
}

/* --- Chi tiết luồng chuyển đổi theo ngày (chỉ tải khi bấm cột biểu đồ) --- */
const flowKey=()=>S.day?`${S.year}-${S.month}-${S.day}`:'';
function resetFlow(){if(S.fctl){S.fctl.abort();S.fctl=null}S.flow=newFlow();paintFlows()}
async function loadFlows(){
  if(S.fctl)S.fctl.abort();
  const key=flowKey();if(!key)return;
  const ctl=S.fctl=new AbortController();
  S.flow=Object.assign(newFlow(),{key,state:'loading'});
  paintFlows();
  try{
    const q=new URLSearchParams({year:S.year,month:S.month,day:S.day});
    const res=await fetch(`/dns-pools/${encodeURIComponent(S.id)}/history-flows.json?${q}`,{credentials:'same-origin',cache:'no-store',headers:{Accept:'application/json'},signal:ctl.signal});
    const type=res.headers.get('content-type')||'',isJson=type.includes('json');
    let data=null;
    if(isJson){try{data=await res.json()}catch(_){data=null}}
    if(ctl!==S.fctl)return;
    if(res.status===422&&data?.error==='flow_limit'){
      S.flow.state='limit';
      S.flow.msg=data.message||'Dữ liệu vượt giới hạn hiển thị. Vui lòng xem Nhật ký chuyển đổi bên dưới.';
      return;
    }
    if(!res.ok||!isJson||!data||!Array.isArray(data.flows)||!data.unidentified)throw new Error((data&&typeof data.message==='string'&&data.message)||errText(res.status,type));
    S.flow.data=data;S.flow.state='ready';
    if(data.flows.length)S.flow.open.add(int(data.flows[0].index));
  }catch(err){
    if((err&&err.name==='AbortError')||ctl!==S.fctl)return;
    S.flow.state='error';
    S.flow.msg=err instanceof TypeError?'Mất kết nối tới panel. Thử lại sau.':(err&&err.message)||'Không tải được chi tiết luồng.';
  }finally{
    if(ctl===S.fctl){S.fctl=null;paintFlows()}
  }
}
function flowRows(evs,un){
  return evs.map(e=>{
    const ph=String(e.phase||''),st=STATUS[ph]?ph.toLowerCase():'other';
    const extra=un?`<td><span class="local-code">${esc(e.local||'-')}</span></td><td>${esc(e.family)}</td>`:'';
    const why=un&&e.why_label?`<small class="dnsh-code">${esc(e.why_label)}</small>`:'';
    const code=e.reason_code?`<small class="dnsh-code">${esc(e.reason_code)}</small>`:'';
    return `<tr><td class="dnsh-flow-step">${un?'':esc(e.step)}</td><td class="dnsh-time"><b>${esc(e.time)}</b></td>${extra}<td class="dnsh-switch"><span title="ID ${esc(e.old_server_id)}">${esc(e.old_server)}</span><span class="dnsh-arrow" aria-hidden="true">→</span><span title="ID ${esc(e.new_server_id)}">${esc(e.new_server)}</span></td><td><span class="dnsh-reason cat-${esc(e.category)}"><i aria-hidden="true"></i>${esc(e.reason)}</span>${code}${why}</td><td><span class="dnsh-status st-${esc(st)}">${esc(e.phase_label||ph)}</span></td></tr>`;
  }).join('');
}
function flowTable(evs,un){
  return `<div class="dnsh-table-wrap"><table class="dnsh-table dnsh-flow-table"><thead><tr><th>${un?'':'Bước'}</th><th>Hoàn tất lúc (UTC+7)</th>${un?'<th>Local</th><th>Family</th>':''}<th>VPS cũ → VPS mới</th><th>Nguyên nhân</th><th>Trạng thái</th></tr></thead><tbody>${flowRows(evs,un)}</tbody></table></div>`;
}
function flowItem(id,head,body,open,cls){
  return `<div class="dnsh-flow${cls||''}${open?' is-open':''}"><button type="button" class="dnsh-flow-head" data-flow="${esc(id)}" aria-expanded="${open}"><span class="dnsh-flow-chev" aria-hidden="true">▸</span>${head}</button>${open?`<div class="dnsh-flow-body">${body}</div>`:''}</div>`;
}
function flowSection(){
  const f=S.flow,scope=`ngày ${pad(S.day)}/${pad(S.month)}/${S.year}`;
  const headEl=(extra)=>`<div class="dnsh-section-head"><h4>Chi tiết chuyển đổi VPS · ${esc(scope)}</h4>${extra||''}</div>`;
  if(f.state==='loading')return `<section class="dnsh-section dnsh-flows" aria-busy="true">${headEl()}<div class="dnsh-flow-state"><span class="dnsh-spin" aria-hidden="true"></span>Đang tải chi tiết luồng…</div></section>`;
  if(f.state==='error'||f.state==='limit'){
    const retry=f.state==='error'?'<button type="button" class="ui-btn ghost sm" data-act="flow-retry">Thử lại</button>':'';
    return `<section class="dnsh-section dnsh-flows">${headEl()}<div class="dnsh-error" role="alert"><p>${esc(f.msg)}</p>${retry}</div></section>`;
  }
  const d=f.data,un=d.unidentified||{total:0,events:[]},unTotal=int(un.total),total=int(d.total);
  if(!total&&!int(d.incomplete))return `<section class="dnsh-section dnsh-flows">${headEl()}<div class="dnsh-empty-month" role="status"><b>Không có lần chuyển đổi VPS hoàn tất nào trong ${esc(scope)}.</b></div></section>`;
  const exp=S.dayTotals[int(d.day)],match=exp===undefined||exp===total;
  const flowsTotal=total-unTotal;
  const badge=match?`<span class="dnsh-flow-ok" title="Tổng các luồng và nhóm Chưa xác định bằng số trên biểu đồ">✓ Khớp biểu đồ</span>`:`<span class="dnsh-flow-warn" role="alert">⚠ Lệch biểu đồ (${esc(exp)})</span>`;
  const sum=`<div class="dnsh-flow-summary"><span>Tổng <b>${esc(total)}</b> lần chuyển đổi = <b>${esc(flowsTotal)}</b> trong ${esc(int(d.flow_count))} luồng + <b>${esc(unTotal)}</b> chưa xác định</span>${badge}<span class="dnsh-flow-actions"><button type="button" class="ui-btn ghost sm" data-flow-all="open">Mở tất cả</button><button type="button" class="ui-btn ghost sm" data-flow-all="close">Thu gọn tất cả</button></span></div>`;
  const items=d.flows.map(fl=>{
    const open=f.open.has(int(fl.index)),t0=String(fl.first_time||'').slice(11),t1=String(fl.last_time||'').slice(11);
    const head=`<b class="dnsh-flow-name">${esc(fl.label)}</b><span class="local-code">${esc(fl.local||'-')}</span><span class="dnsh-fam">${esc(fl.family_label)}</span><span class="dnsh-flow-count"><b>${esc(int(fl.total))}</b> lần chuyển đổi</span><small>${esc(t0)}${t1&&t1!==t0?' → '+esc(t1):''}</small>`;
    return flowItem(int(fl.index),head,open?flowTable(fl.events||[],false):'',open);
  }).join('');
  let unHtml='';
  if(unTotal){
    const open=f.open.has('un');
    const head=`<b class="dnsh-flow-name">Chưa xác định</b><span class="dnsh-flow-count"><b>${esc(unTotal)}</b> lần chuyển đổi</span><small>Không đủ dữ liệu xác minh luồng; không suy đoán Slot, IP hay thời điểm bắt đầu</small>`;
    unHtml=flowItem('un',head,open?flowTable(un.events||[],true):'',open,' is-unknown');
  }
  const inc=int(d.incomplete)>0?`<p class="dnsh-flow-note">Còn ${esc(int(d.incomplete))} sự kiện chưa hoàn tất (đang chạy, lỗi hoặc đã hủy) — xem trong Nhật ký chuyển đổi bên dưới; không tính vào tổng này.</p>`:'';
  const note=`<p class="dnsh-flow-note">${esc(d.note||'Số luồng chỉ là nhãn hiển thị theo ngày.')} Thời gian là lúc chuyển đổi hoàn tất.</p>`;
  return `<section class="dnsh-section dnsh-flows">${headEl()}${sum}<div class="dnsh-flow-list">${items}${unHtml}</div>${inc}${note}</section>`;
}
function focusedFlowButton(){return document.activeElement?.closest('#dnsh-flows button')}
function paintFlows(focus=focusedFlowButton()){
  const host=E.body&&E.body.querySelector('#dnsh-flows');
  if(!host)return;
  const f=S.flow;
  try{host.innerHTML=f.key&&f.key===flowKey()&&f.state?flowSection():''}
  catch(_){host.innerHTML='<section class="dnsh-section dnsh-flows"><div class="dnsh-error" role="alert"><p>Không hiển thị được chi tiết luồng. Nhật ký bên dưới vẫn dùng được.</p></div></section>'}
  if(focus){
    const {flow,flowAll,act}=focus.dataset;
    const replacement=[...host.querySelectorAll('button')].find(b=>
      b.dataset.flow===flow&&b.dataset.flowAll===flowAll&&b.dataset.act===act);
    (replacement||E.dialog).focus({preventScroll:true});
  }
}

function chart(d){
  const days=d.per_day||[],maxDay=int(d.max_day)||days.length,bc=d.by_category||{};
  const max=Math.max(1,...days.map(x=>int(x.total)));
  const bars=days.map(x=>{
    const fut=x.day>maxDay,sel=String(S.day)===String(x.day),tot=int(x.total);
    const parts=CATS.filter(c=>x[c]).map(c=>`${S.labels[c]}: ${x[c]}`).join(', ');
    const tip=fut?`${pad(x.day)}/${pad(d.month)}: chưa đến`:`${pad(x.day)}/${pad(d.month)}: ${tot} lần${parts?' — '+parts:''}`;
    const segs=CATS.map(c=>x[c]?`<i class="seg-${c}" style="height:${(int(x[c])/max*100).toFixed(2)}%"></i>`:'').join('');
    return `<button type="button" class="dnsh-bar${sel?' is-selected':''}" data-day="${int(x.day)}" title="${esc(tip)}" aria-label="${esc(tip)}" aria-pressed="${sel}"${fut?' disabled':''}><em class="dnsh-bar-val${tot?'':' is-zero'}">${fut?'':tot}</em><span class="dnsh-bar-fill">${segs}</span><small>${int(x.day)}</small></button>`;
  }).join('');
  const legend=CATS.map(c=>`<span><i class="seg-${c}"></i>${esc(S.labels[c])} <b>${int(bc[c])}</b></span>`).join('');
  return `<section class="dnsh-section"><div class="dnsh-section-head"><h4>Số lần đổi hoàn tất theo ngày</h4><small>Bấm vào cột để lọc theo ngày và xem chi tiết luồng, bấm lại để bỏ lọc</small></div><div class="dnsh-chart-scroll"><div class="dnsh-chart" style="--dnsh-days:${days.length||1}">${bars}</div></div><div class="dnsh-legend">${legend}</div><button type="button" class="dnsh-journal-link" data-act="journal">↓ Xem nhật ký chuyển đổi <span class="dnsh-journal-count">${int(d.total_events)} sự kiện nhật ký</span></button></section>`;
}

function daily(d){
  const days=d.per_day||[],maxDay=int(d.max_day)||days.length,bc=d.by_category||{};
  const head=`<tr><th>Ngày</th><th class="num">Tổng</th>${CATS.map(c=>`<th class="num"><span class="lg">${esc(CAT_COL[c])}</span><span class="sm">${esc(CAT_SHORT[c])}</span></th>`).join('')}</tr>`;
  const rows=days.map(x=>{
    const fut=x.day>maxDay,sel=String(S.day)===String(x.day);
    const cells=CATS.map(c=>`<td class="num${int(x[c])?' cat-'+c:' is-zero'}">${fut?'–':int(x[c])}</td>`).join('');
    return `<tr class="${sel?'is-selected':''}${fut?' is-future':''}"><td><button type="button" class="dnsh-day-btn" data-day="${int(x.day)}" aria-pressed="${sel}"${fut?' disabled':''}>${pad(x.day)}/${pad(d.month)}</button></td><td class="num${int(x.total)?'':' is-zero'}"><b>${fut?'–':int(x.total)}</b></td>${cells}</tr>`;
  }).join('');
  const foot=`<tr><td>Cả tháng</td><td class="num"><b>${int(d.month_total)}</b></td>${CATS.map(c=>`<td class="num"><b>${int(bc[c])}</b></td>`).join('')}</tr>`;
  return `<section class="dnsh-section"><div class="dnsh-section-head"><h4>Bảng theo ngày</h4><small>Bấm vào ngày để lọc nhật ký</small></div><div class="dnsh-daily-wrap"><table class="dnsh-daily"><thead>${head}</thead><tbody>${rows}</tbody><tfoot>${foot}</tfoot></table></div></section>`;
}

function table(d){
  const ev=d.events||[],total=int(d.total_events),doneTotal=int(d.month_total),per=int(d.per_page)||S.per,pages=Math.max(1,int(d.pages)||Math.ceil(total/per)),page=int(d.page)||1;
  const scope=d.day?`ngày ${pad(d.day)}/${pad(d.month)}/${d.year}`:`tháng ${pad(d.month)}/${d.year}`;
  const rows=ev.map(e=>{
    const ph=String(e.phase||''),st=STATUS[ph]?ph.toLowerCase():'other';
    const started=ph!=='DONE'&&e.started&&e.started!==e.time?`<small>Bắt đầu ${esc(e.started)}</small>`:'';
    const nu=e.new_server?`<span title="ID ${esc(e.new_server_id)}">${esc(e.new_server)}</span>`:'<span class="dnsh-muted">Chưa có</span>';
    const code=e.reason_code?`<small class="dnsh-code">${esc(e.reason_code)}</small>`:'';
    return `<tr><td class="dnsh-time"><b>${esc(e.time)}</b>${started}</td><td><span class="local-code">${esc(e.local||'-')}</span></td><td>${esc(e.family)}</td><td class="dnsh-switch"><span title="ID ${esc(e.old_server_id)}">${esc(e.old_server)}</span><span class="dnsh-arrow" aria-hidden="true">→</span>${nu}</td><td><span class="dnsh-reason cat-${esc(e.category)}"><i aria-hidden="true"></i>${esc(e.reason)}</span>${code}</td><td><span class="dnsh-status st-${esc(st)}">${esc(e.phase_label||ph)}</span></td></tr>`;
  }).join('');
  const body=rows||`<tr><td colspan="6"><div class="ui-empty sm">Không có lần đổi VPS nào khớp bộ lọc trong ${esc(scope)}.</div></td></tr>`;
  const from=total?(page-1)*per+1:0,to=Math.min(total,page*per);
  const pager=pages>1?`<div class="dnsh-pager-btns"><button type="button" class="ui-btn ghost sm" data-page="${page-1}"${page<=1?' disabled':''}>‹ Trước</button><span class="dnsh-page-no">Trang ${page}/${pages}</span><button type="button" class="ui-btn ghost sm" data-page="${page+1}"${page>=pages?' disabled':''}>Sau ›</button></div>`:'';
  return `<section class="dnsh-section" id="dnsh-event-log"><div class="dnsh-section-head"><h4>Nhật ký chuyển đổi · ${esc(scope)}</h4><small><span class="dnsh-journal-count">${total?`${from}–${to} / `:''}<b>${total}</b> sự kiện nhật ký</span> · ${doneTotal} lần đổi hoàn tất trong tháng</small></div><div class="dnsh-table-wrap"><table class="dnsh-table"><thead><tr><th>Thời gian</th><th>Local</th><th>Family</th><th>VPS cũ → VPS mới</th><th>Lý do</th><th>Trạng thái</th></tr></thead><tbody>${body}</tbody></table></div><div class="dnsh-pager">${pager}</div></section>`;
}

function onClick(e){
  if(e.target===R){close();return}
  const t=e.target.closest&&e.target.closest('button,a');
  if(!t||!R.contains(t)||t.disabled)return;
  if(t.classList.contains('dnsh-close')){close();return}
  if(t.dataset.act==='retry'){load();return}
  if(t.dataset.act==='journal'){R.querySelector('#dnsh-event-log')?.scrollIntoView({behavior:'smooth',block:'start'});return}
  if(t.dataset.act==='flow-retry'){loadFlows();return}
  if(t.dataset.flow!==undefined){const k=t.dataset.flow==='un'?'un':parseInt(t.dataset.flow,10);S.flow.open.has(k)?S.flow.open.delete(k):S.flow.open.add(k);paintFlows();return}
  if(t.dataset.flowAll){
    const fl=S.flow.data;S.flow.open.clear();
    if(t.dataset.flowAll==='open'&&fl){fl.flows.forEach(x=>S.flow.open.add(int(x.index)));if(int(fl.unidentified&&fl.unidentified.total))S.flow.open.add('un')}
    paintFlows();return;
  }
  if(t.dataset.day){
    S.day=String(S.day)===t.dataset.day?'':t.dataset.day;E.day.value=S.day;
    resetFlow();
    // Chi tiết luồng chỉ được truy vấn khi bấm cột biểu đồ (không phải bảng ngày / bộ lọc).
    if(S.day&&t.classList.contains('dnsh-bar'))loadFlows();
    reload();return;
  }
  if(t.dataset.page){S.page=Math.max(1,parseInt(t.dataset.page,10)||1);load();E.body.scrollTop=0}
}
function onKey(e){
  if(e.key==='Escape'){e.preventDefault();close();return}
  if(e.key!=='Tab')return;
  const f=[...E.dialog.querySelectorAll('a[href],button:not([disabled]),select,input')].filter(x=>x.offsetParent!==null);
  if(!f.length)return;
  const a=f[0],z=f[f.length-1],cur=document.activeElement;
  if(!f.includes(cur)){e.preventDefault();(e.shiftKey?z:a).focus();return}
  if(e.shiftKey&&cur===a){e.preventDefault();z.focus()}
  else if(!e.shiftKey&&cur===z){e.preventDefault();a.focus()}
}

function open(id,name,trigger){
  build();
  const t=vnToday();
  Object.assign(S,{id,name,year:t.y,month:t.m,day:'',reason:'',status:'',q:'',page:1,back:trigger||document.activeElement});
  if(S.fctl){S.fctl.abort();S.fctl=null}S.flow=newFlow();
  E.reason.value='';E.status.value='';E.q.value='';
  fillYears();fillMonths();fillDays();
  E.title.textContent=`Lịch sử đổi VPS · ${name}`;
  E.meta.textContent='Giờ Việt Nam (UTC+7)';
  E.body.innerHTML='<div class="dnsh-loading">Đang tải lịch sử…</div>';
  R.hidden=false;document.documentElement.classList.add('dnsh-lock');
  E.dialog.focus();
  load();
}
function close(){
  if(!R||R.hidden)return;
  if(S.ctl){S.ctl.abort();S.ctl=null}
  if(S.fctl){S.fctl.abort();S.fctl=null}
  clearTimeout(S.timer);setLoading(false);
  R.hidden=true;document.documentElement.classList.remove('dnsh-lock');
  if(S.back&&typeof S.back.focus==='function')S.back.focus();
}

document.addEventListener('click',e=>{
  const b=e.target&&e.target.closest?e.target.closest('.dns-hist-open'):null;
  if(!b)return;
  e.preventDefault();
  const id=parseInt(b.dataset.poolId,10);
  if(id>0)open(id,b.dataset.poolName||'',b);
});
})();
