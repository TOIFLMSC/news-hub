"use strict";
const $=q=>document.querySelector(q);
const ui=id=>document.getElementById(id);
const create=(tag,text,cls)=>{
  const el=document.createElement(tag);
  if(text!=null) el.textContent=text;
  if(cls)el.className=cls;
  return el;
};
function button(label,fn,cls){
  const el=create("button",label,cls);
  el.type="button";
  el.onclick=()=>Promise.resolve(fn(el)).catch(error);
  return el;
}
let toastTimer;
function toast(msg,undo){
  const t=ui("toast");t.replaceChildren(msg);t.hidden=false;
  if(undo)t.append(button("Отменить",async()=>{t.hidden=true;await undo()}));
  clearTimeout(toastTimer);toastTimer=setTimeout(()=>t.hidden=true,4200);
}
function error(e){
  if(e.status===401){sessionStorage.removeItem("session");location.reload();return}
  toast(e.status===507?"Мало места. Сбор временно остановлен.":"Не удалось загрузить данные. Повтори попытку.");
}
let session=sessionStorage.getItem("session");
async function api(path,body,image=false){
  const headers={};
  if(session)headers.Authorization="Bearer "+session;
  const options={headers,cache:"no-store"};
  if(body!==undefined){options.method="POST";headers["Content-Type"]="application/json";options.body=JSON.stringify(body)}
  const resp=await fetch(path,options);
  if(!resp.ok)throw Object.assign(new Error("Request failed"),{status:resp.status});
  return image?resp.blob():resp.json();
}
let generation=-1,qrUrl="",entered=false,polling=false,pollTimer;
function authState(title,text,step){
  ui("headline").textContent=title;
  ui("state").textContent=text;
  ui("code").hidden=ui("steps").hidden=step!=="qr";
  const pwd=ui("password");
  if(step==="password"&&pwd.hidden){pwd.hidden=false;ui("secret").focus()}
  if(step!=="password"){pwd.hidden=true;ui("secret").value=""}
  ui("retry").hidden=step!=="retry";
  if(step!=="qr"&&qrUrl){URL.revokeObjectURL(qrUrl);qrUrl="";generation=-1;$("#code img").removeAttribute("src")}
}
async function poll(){
  if(polling)return;
  polling=true;clearTimeout(pollTimer);
  try{
    const a=await api("/api/auth");
    if(a.state==="ready"){
      ui("connection").textContent=a.connection==="Ready"?"":"Обновление…";
      if(!entered){
        entered=true;authState("Telegram подключён","");
        ui("auth").hidden=true;ui("workspace").hidden=$("nav").hidden=false;
        await switchView(false);
      }
    }else{
      if(entered){location.reload();return}
      if(a.state==="available"){
        authState("Вход в Telegram","Получаем QR-код…");await api("/api/auth/qr",{});
      }else if(a.state==="qr"){
        if(generation!==a.generation){
          const data=await api("/api/auth/image?generation="+a.generation,undefined,true);
          if(qrUrl)URL.revokeObjectURL(qrUrl);
          qrUrl=URL.createObjectURL(data);$("#code img").src=qrUrl;generation=a.generation;
        }
        authState("Вход в Telegram","Код обновляется автоматически.","qr");
      }else if(a.state==="password"){
        if(ui("password").hidden)authState("Двухэтапная проверка","Введи пароль только в этом окне.","password");
      }else if(a.state==="mismatch"){
        authState("Другой аккаунт","Этот News Hub уже связан с другим аккаунтом.");
      }else if(["starting","connecting"].includes(a.state)){
        authState("Подключение Telegram","Проверяем сессию…");
      }else authState("Telegram недоступен","Проверь подключение сервиса.","retry");
    }
  }catch(e){
    if(e.status===401)return error(e);
    if(entered)ui("connection").textContent="Нет связи";
    else authState("Нет связи с Telegram","Проверь, запущен ли News Hub Worker.","retry");
  }finally{polling=false;pollTimer=setTimeout(poll,entered?15000:2000)}
}
ui("retry").onclick=poll;
ui("password").onsubmit=async e=>{
  e.preventDefault();
  const input=ui("secret"),pw=input.value;input.value="";
  const submit=$("#password button");submit.disabled=true;
  try{await api("/api/auth/password",{password:pw});await poll()}
  catch(e){ui("state").textContent=e.status===400?"Неверный пароль. Попробуй ещё раз.":"Не удалось войти. Повтори позже.";input.focus()}
  finally{submit.disabled=false}
};
async function boot(){
  const grant=new URLSearchParams(location.hash.slice(1)).get("ticket");
  history.replaceState(null,"","/");
  if(grant){
    try{session=(await api("/session",{ticket:grant})).session;sessionStorage.setItem("session",session)}
    catch{session=null}
  }
  if(!session){authState("News Hub","Открой ярлык News Hub на своём компьютере, чтобы начать защищённый сеанс.");return}
  await poll();
}
const sc=ui("scroll"),posts=ui("posts");
let folder="main",directory,chat=null,news=false,epoch=0,loading=false,end=false,topEnd=false,gap=false;
let redraw=0,settle=0,viewTimer=0,loadTimer=0,lastSeen=new Set(),marked=new Set();
function renderDirectory(){
  if(!directory)return;
  const filter=ui("search").value.toLowerCase();
  const items=directory.chats.filter(c=>c.name.toLowerCase().includes(filter));
  ui("chats").replaceChildren(...items.map(c=>{
    const b=button("",()=>openChat(c),chat?.id===c.id?"selected":"");
    b.append(create("span",c.saved?"★":Array.from(c.name)[0],"avatar"),create("b",c.saved?"Избранное":c.name),
      create("small",c.preview||(c.channel?"Канал":"Чат")));
    if(c.unread)b.append(create("em",c.unread));return b;
  }));
  if(!items.length)ui("chats").append(create("p",directory.loading?"Загружаем чаты…":folder==="active"?"Первая оценка добавит канал сюда.":"Чаты не найдены","empty"));
}
async function refresh(){
  const id=++redraw;
  const d=await api("/api/chats?folder="+folder);
  if(id!==redraw||news)return;
  directory=d;
  const choices=[["active","На разбор · "+d.total],["main","Все чаты"],...Object.entries(d.folders),["archive","Архив"]];
  ui("folders").replaceChildren(...choices.map(([key,name])=>button(name,()=>{
    folder=key;ui("search").value="";return refresh();
  },folder===key?"selected":"")));
  renderDirectory();
  if(d.paused)ui("connection").textContent="Сбор приостановлен · мало места";
  if(d.loading)setTimeout(()=>{if(id===redraw&&!news)refresh().catch(error)},1200);
}
ui("search").oninput=renderDirectory;
function empty(text){posts.replaceChildren(create("p",text,"empty"))}
function reset(){
  ui("readHere")?.remove();
  epoch++;loading=false;topEnd=end=gap=false;lastSeen.clear();marked.clear();
  ui("toast").hidden=true;
  clearTimeout(settle);clearTimeout(viewTimer);clearTimeout(loadTimer);
  for(const el of posts.querySelectorAll("video,audio"))unload(el);
  posts.replaceChildren();sc.scrollTop=0;
  ui("toggle").hidden=true;ui("desc").textContent="";
}
async function switchView(feed){
  reset();news=feed;chat=null;const id=epoch;
  ui("workspace").classList.toggle("opened",feed);
  ui("workspace").classList.toggle("feed",feed);
  $("aside").hidden=feed;
  ui("back").hidden=feed;
  ui("news").classList.toggle("selected",feed);ui("tg").classList.toggle("selected",!feed);
  ui("title").textContent=feed?"Новости":"Telegram";
  await api("/api/open/0",{});
  if(id!==epoch)return;
  if(feed){
    empty("Собираем непрочитанное…");
    const [rows,status]=await Promise.all([api("/api/feed"),api("/api/status")]);
    if(id!==epoch)return;
    ui("desc").textContent="На разбор · "+status.sources+(status.queued?"  ·  В очереди "+status.queued:"");
    if(rows.length){
      posts.replaceChildren(...rows.map(article));
      posts.append(button("Обновить ленту",()=>switchView(true)));
      schedule();
    }else empty(!status.sources?"Оцени пост в Telegram, чтобы подключить первый канал.":status.queued?"Посты ждут обработки на компьютере.":"Свежих рекомендаций пока нет.");
  }else{empty("Выбери чат слева");await refresh()}
}
ui("news").onclick=()=>switchView(true).catch(error);
ui("tg").onclick=ui("back").onclick=()=>switchView(false).catch(error);
async function openChat(c){
  reset();const id=epoch;chat=c;
  ui("workspace").classList.add("opened");
  ui("title").textContent=c.saved?"Избранное":c.name;
  ui("desc").textContent=c.channel?"Канал · оценки видны только тебе":"Чат";
  renderDirectory();empty("Загружаем сообщения…");
  await api("/api/open/"+c.id,{});
  if(id===epoch)await page("first");
}
function channelControl(excluded){
  if(!chat?.channel)return;
  const b=ui("toggle");
  b.hidden=!chat.active&&!excluded;
  b.textContent=excluded?"Вернуть в разбор":"Исключить из разбора";
  b.onclick=async()=>{
    try{
      await api("/api/"+(excluded?"resume":"exclude")+"?source="+chat.id,{});
      chat.active=excluded;channelControl(!excluded);await refresh();
    }catch(e){error(e)}
  };
  for(const f of posts.querySelectorAll("footer"))f.hidden=!b.hidden&&!chat.active;
}
async function page(dir){
  if(loading||!chat)return;
  loading=true;
  const id=epoch,c=chat;
  const old=posts.querySelectorAll("article[data-mid]");
  const anchor=(dir==="before"?old[0]:old[old.length-1])?.dataset.mid||0;
  try{
    const data=await api("/api/history/"+c.id+"?direction="+dir+"&anchor="+anchor);
    if(id!==epoch)return;
    if(dir==="first")posts.replaceChildren();
    if(data.gap){
      gap=true;ui("desc").textContent="Есть более ранние непрочитанные";
      const read=button("Читать с этого места",b=>{
        if(confirm("Отметить более ранние сообщения прочитанными в Telegram?")){
          gap=false;b.remove();schedule();
        }
      });
      read.id="readHere";ui("bar").append(read);
    }
    const before=sc.scrollHeight;
    const nodes=data.messages.filter(m=>!posts.querySelector('[data-mid="'+m.mid+'"]')).map(article);
    if(dir==="before"){posts.prepend(...nodes);sc.scrollTop+=sc.scrollHeight-before;topEnd=!nodes.length}
    else{
      posts.append(...nodes);
      if(dir==="first"){
        const first=[...posts.children].find(a=>Number(a.dataset.mid)>Number(data.boundary));
        sc.scrollTop=first&&c.unread?first.offsetTop-posts.offsetTop:sc.scrollHeight;
        if(!nodes.length)empty("Нет сообщений.");
      }
      if(dir==="after"&&!nodes.length){
        end=true;if(c.channel)showSponsors(c.id,id).catch(()=>{});
      }
    }
    channelControl(data.excluded);
    if(nodes.length)schedule();
  }finally{if(epoch===id)loading=false}
}
async function showSponsors(cid,id){
  if(posts.querySelector(".sponsor"))return;
  const d=await api("/api/sponsors/"+cid);
  if(id!==epoch)return;
  const a=d.ads[0];if(!a)return;
  const box=create("article",null,"sponsor");box.dataset.sponsor=a.mid;
  box.append(create("p",a.recommended?"Рекомендация":"Реклама","empty"),create("p",a.title),create("p",a.text));
  if(a.info||a.sponsor)box.append(create("p",[a.info,a.sponsor].filter(Boolean).join(" · ")));
  box.append(button(a.button,async()=>{
    const url=new URL(a.url);
    if(["http:","https:"].includes(url.protocol)&&confirm("Открыть "+url.hostname+"?")){
      window.open(url.href,"_blank","noopener,noreferrer");await api("/api/sponsor/"+cid+"/"+a.mid,{});
    }
  }));
  posts.append(box);schedule();
}
function article(m){
  const el=create("article");
  el.dataset.mid=m.mid;el.dataset.source=m.source;
  const by=create("div",null,"by");
  if(news&&m.name)by.append(create("b",m.name));
  by.append(create("time",new Date(m.published*1000).toLocaleString("ru",{day:"numeric",month:"short",hour:"2-digit",minute:"2-digit"})));
  el.append(by);
  if(m.media){
    const add=()=>{
      const tag=m.media.mime.startsWith("image")?"img":m.media.mime.startsWith("video")?"video":"audio";
      const player=create(tag);
      player.dataset.url="/media/"+m.source+"/"+m.mid;
      if(tag!=="img"){player.controls=true;player.playsInline=true;player.preload="none"}
      else player.alt="Фотография";
      if(m.media.width&&m.media.height){player.width=m.media.width;player.height=m.media.height;player.style.aspectRatio=m.media.width+"/"+m.media.height;player.style.height="auto"}
      player.onerror=()=>{if(player.hasAttribute("src"))player.replaceWith(button("Загрузить ещё раз",b=>{b.replaceWith(player);player.src=player.dataset.url}))};
      el.insertBefore(player,by.nextSibling);schedule();
    };
    if(m.media.spoiler)el.append(button("Показать вложение",b=>{b.remove();add()}));else add();
  }
  if(m.body)el.append(create("p",m.body));
  else if(!m.media)el.append(create("p","Вложение доступно в Telegram","empty"));
  if((news||chat?.channel)&&!chat?.protected&&!m.out&&m.rateable!==false)actions(el,m);
  return el;
}
function actions(el,m){
  const foot=create("footer");el.append(foot);
  const reasons=[["topic","Не моя тема"],["repeat","Уже видел"],["style","Не нравится подача"]];
  async function vote(label,undo=true){
    const prev=m.label;
    await api("/api/decision",{source:m.source,mid:m.mid,label:label||"remove"});
    m.label=label;draw();
    if(!news&&chat?.id===m.source&&label){chat.active=true;channelControl(false);refresh().catch(error)}
    if(undo)toast(prev||!label?"Оценка изменена":"Оценка сохранена · канал в разборе",()=>vote(prev,false));
  }
  function draw(){
    const up=button("Интересно",()=>vote(m.label==="like"?null:"like"),m.label==="like"?"chosen":"");
    const neg=m.label&&m.label!=="like";
    const down=button("Неинтересно",async()=>{
      if(neg)return vote(null);
      await vote("dislike");
      for(const [k,n] of reasons)foot.append(button(n,()=>vote(k)));
    },neg?"down chosen":"down");
    for(const btn of [up,down]){
      btn.setAttribute("aria-pressed",String(btn.classList.contains("chosen")));
      const icon=document.createElementNS("http://www.w3.org/2000/svg","svg");
      icon.setAttribute("viewBox","0 0 24 24");
      const path=document.createElementNS(icon.namespaceURI,"path");
      path.setAttribute("d","M7 10H3v11h4zm0 0 5-8c2 0 3 2 2 5l-1 2h6q3 0 2 4l-2 6q-.6 2-3 2H7");
      if(btn===down)path.setAttribute("transform","rotate(180 12 12)");
      icon.append(path);btn.prepend(icon);
    }
    foot.replaceChildren(up,down);
  }
  draw();
}
function unload(el){
  if(!el.hasAttribute("src"))return;
  if(el.tagName!=="IMG"){el.pause();el.removeAttribute("src");el.load()}
  else el.removeAttribute("src");
}
function preload(){
  const area=sc.getBoundingClientRect(),h=area.height;
  let videos=0;
  for(const el of posts.querySelectorAll("[data-url]")){
    const r=el.getBoundingClientRect(),photo=el.tagName==="IMG";
    const ahead=r.top-area.bottom,behind=area.top-r.bottom;
    if(behind>h||ahead>2*h){if(photo||el.paused)unload(el);continue}
    if(!photo&&behind>0&&el.paused)continue;
    if(!photo&&videos++>0&&ahead>0){if(el.paused)unload(el);continue}
    if(!photo)el.preload="auto";
    if(!el.hasAttribute("src"))el.src=el.dataset.url;
  }
}
function record(){
  if(document.hidden||!document.hasFocus())return;
  const r=sc.getBoundingClientRect();
  for(const el of posts.querySelectorAll("article")){
    const b=el.getBoundingClientRect(),visible=Math.min(b.bottom,r.bottom)-Math.max(b.top,r.top);
    const mid=el.dataset.mid||el.dataset.sponsor;
    const key=el.dataset.source+"/"+mid;
    if(visible<(el.dataset.sponsor?b.height:Math.min(b.height,r.height)*.6)||b.bottom>r.bottom+12)continue;
    if(chat&&!gap&&(el.dataset.sponsor||el.dataset.source===chat.id)&&!lastSeen.has(key)){
      lastSeen.add(key);
      api("/api/visible/"+chat.id+"/"+mid,{}).catch(()=>lastSeen.delete(key));
    }
    if(news&&!marked.has(key)){
      marked.add(key);
      api("/api/decision",{source:el.dataset.source,mid,label:"seen"}).catch(()=>marked.delete(key));
    }
  }
}
function schedule(){
  clearTimeout(settle);clearTimeout(viewTimer);clearTimeout(loadTimer);
  if(document.hidden)return;
  settle=setTimeout(preload,85);
  viewTimer=setTimeout(record,1500);
  loadTimer=setTimeout(()=>{
    if(!chat||loading)return;
    if(!end&&sc.scrollHeight-sc.clientHeight-sc.scrollTop<240)page("after").catch(error);
    else if(!topEnd&&sc.scrollTop<135)page("before").catch(error);
  },180);
}
sc.addEventListener("scroll",schedule,{passive:true});
window.addEventListener("resize",schedule);
window.addEventListener("focus",schedule);
window.addEventListener("blur",()=>clearTimeout(viewTimer));
document.addEventListener("visibilitychange",schedule);
setInterval(()=>{
  if(!entered||document.hidden||news)return;
  refresh().catch(()=>{});
  if(chat&&end&&sc.scrollHeight-sc.clientHeight-sc.scrollTop<150)page("after").catch(()=>{});
},30000);
boot().catch(error);
