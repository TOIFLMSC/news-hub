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
  if(!resp.ok){
    const detail=await resp.json().catch(()=>({}));
    throw Object.assign(new Error(typeof detail.detail==="string"&&resp.status===409?detail.detail:"Request failed"),{status:resp.status});
  }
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
  const items=directory.chats.filter(c=>(chatName(c)+" "+c.name).toLowerCase().includes(filter));
  pagedList(ui("chats"),items,c=>{
    const b=button("",()=>openChat(c),chat?.id===c.id?"selected":"");
    b.dataset.cid=c.id;b.title=chatName(c);b.setAttribute("aria-label",chatName(c));
    b.append(portrait(c),create("b",chatName(c)),
      create("small",c.forum?"Темы · "+(c.preview||"Обсуждения"):c.preview||(c.channel?"Канал":"Чат")));
    if(c.unread)b.append(create("em",c.unread));return b;
  },JSON.stringify([folder,filter]));
  if(!items.length)ui("chats").append(create("p",directory.loading?"Загружаем чаты…":folder==="active"?"Первая оценка добавит канал сюда.":"Чаты не найдены","empty"));
}
async function refresh(){
  const id=++redraw;
  const d=await api("/api/chats?folder="+folder);
  if(id!==redraw||news)return;
  directory=d;
  const choices=[["active","На разбор · "+d.total],["main","Все чаты"],...Object.entries(d.folders),["archive","Архив"]];
  ui("folders").replaceChildren(...choices.map(([key,name])=>button(name,()=>{
    hideTopics();folder=key;ui("search").value="";return refresh();
  },folder===key?"selected":"")));
  renderDirectory();
  if(d.paused)ui("connection").textContent="Сбор приостановлен · мало места";
  if(d.loading)setTimeout(()=>{if(id===redraw&&!news)refresh().catch(error)},1200);
}
ui("search").oninput=renderDirectory;
function empty(text){posts.replaceChildren(create("p",text,"empty"))}
function reset(){
  firstReady=false;composer.hidden=true;sendContext=null;
  topic=null;topicButton.hidden=true;heading(null);clearPhotos(posts);
  ui("readHere")?.remove();
  epoch++;loading=false;topEnd=end=gap=false;lastSeen.clear();marked.clear();
  ui("toast").hidden=true;
  clearTimeout(settle);clearTimeout(viewTimer);clearTimeout(loadTimer);
  for(const el of posts.querySelectorAll("video,audio"))unload(el);
  posts.replaceChildren();sc.scrollTop=0;
  ui("toggle").hidden=true;ui("desc").textContent="";
}
async function switchView(feed){
  hideTopics();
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
ui("tg").onclick=()=>switchView(false).catch(error);
ui("back").onclick=()=>{
  if(chat?.forum&&forum?.id===chat.id){
    ui("workspace").classList.remove("opened");ui("threadBack").focus();
  }else switchView(false).catch(error);
};
let firstReady=false;
async function openChat(c,t=null,chosen=false){
  if(c.forum&&!chosen){browseTopics(c);return}
  if(!c.forum)hideTopics();
  reset();const id=epoch;chat=c;topic=t;
  topicButton.hidden=!c.forum;heading(c);
  ui("workspace").classList.add("opened");
  ui("title").textContent=t?t.name:chatName(c);
  ui("desc").textContent=t?c.name:c.channel?"Канал · оценки видны только тебе":c.forum?"Все сообщения":c.group?"Группа":"Чат";
  for(const row of ui("chats").children)row.classList.toggle("selected",row.dataset.cid===c.id);
  empty("Загружаем сообщения…");
  selectTopic();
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
  for(const f of posts.querySelectorAll(".votes"))f.hidden=!b.hidden&&!chat.active;
}
async function page(dir){
  if(loading||!chat||(!firstReady&&dir!=="first"))return;
  loading=true;
  const id=epoch,c=chat;
  const old=posts.querySelectorAll("article[data-mid]");
  const anchor=(dir==="before"?old[0]?.dataset.first:old[old.length-1]?.dataset.mid)||0;
  try{
    const tid=topic?.id||0;
    let data;
    if(dir==="first"){
      const url="/api/open/"+c.id+"?topic="+tid+"&first=true";
      try{data=await api(url,{})}
      catch(err){
        if(id!==epoch)return;
        if(err.status!==504)throw err;
        empty("Telegram отвечает дольше обычного. Повторяем запрос…");
        data=await api(url,{});
      }
    }else data=await api("/api/history/"+c.id+"?direction="+dir+"&anchor="+anchor+"&topic="+tid);
    if(id!==epoch)return;
    if(dir==="first"||data.messages.length)posts.querySelectorAll(":scope > .empty").forEach(n=>n.remove());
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
    const nodes=[];
    for(const m of data.messages){
      const album=m.album&&m.album!=="0";
      const existing=album?[...posts.children].find(el=>el.dataset.album===m.album&&el.dataset.source===m.source):null;
      if(existing){
        const parts=new Map();
        for(const x of [...(existing.message.parts||[existing.message]),...(m.parts||[m])])parts.set(x.mid,x);
        if(parts.size>(existing.message.parts?.length||1)){
          const seq=[...parts.values()].sort((a,b)=>Number(a.mid)-Number(b.mid));
          const updated={...m,parts:seq,mid:seq.at(-1).mid,first:seq[0].mid,label:m.label||existing.message.label};
          clearPhotos(existing);existing.replaceWith(article(updated));
        }
      }else if(!posts.querySelector('[data-mid="'+m.mid+'"]'))nodes.push(article(m));
    }
    const insert=where=>{
      posts[where](...nodes);
      if(nodes.length&&!c.channel)dateBreaks();
    };
    if(dir==="before"){insert("prepend");sc.scrollTop+=sc.scrollHeight-before;topEnd=!nodes.length}
    else{
      insert("append");
      if(dir==="first"){
        const first=[...posts.children].find(a=>Number(a.dataset.mid)>Number(data.boundary));
        const start=first?.previousElementSibling?.classList.contains("day")?first.previousElementSibling:first;
        sc.scrollTop=start&&(topic?.unread??c.unread)?start.offsetTop-posts.offsetTop:sc.scrollHeight;
        if(!nodes.length)empty("Нет сообщений.");
      }
      if(dir==="after"&&!nodes.length){
        end=true;if(c.channel)showSponsors(c.id,id).catch(()=>{});
      }
    }
    channelControl(data.excluded);
    if(dir==="first"){
      firstReady=true;
      prepareComposer(id,c,tid);
    }
    if(nodes.length||(dir==="after"&&!topEnd&&sc.scrollTop<135))schedule();
  }catch(e){
    if(id!==epoch)return;
    if(dir==="first"){empty("История недоступна.");posts.append(button("Повторить",()=>openChat(c,topic,true)))}
    throw e;
  }finally{if(epoch===id)loading=false}
}
const dayLabel=new Intl.DateTimeFormat("ru",{day:"numeric",month:"long",year:"numeric"});
function dateBreaks(){
  let last=null;
  for(const el of posts.querySelectorAll("article.bubble")){
    const date=dayLabel.format(el.message.published*1000);
    const old=el.previousElementSibling;
    if(date!==last){
      if(!old?.classList.contains("day"))el.before(create("div",date,"day"));
    }else if(old?.classList.contains("day"))old.remove();
    last=date;
  }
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
function mountMedia(host,m,preview=false){
  const items=(m.parts||[m]).filter(x=>x.media);
  if(!items.length)return;
  const grid=create("div",null,"attachments");
  if(items.length>1&&items.every(x=>!x.media.mime.startsWith("audio"))){
    grid.classList.add("album","count"+items.length);
  }
  host.append(grid);
  for(const item of items){
    const slot=create("div",null,"tile");grid.append(slot);
    function add(){
      const tag=item.media.mime.startsWith("image")?"img":item.media.mime.startsWith("video")?"video":"audio";
      const player=create(tag);
      const url="/media/"+item.source+"/"+item.mid;
      if(tag!=="img"){player.controls=true;player.playsInline=true;player.preload=preview?"metadata":"none"}
      else{
        player.alt="Фотография";
        if(!preview){
          player.tabIndex=0;player.setAttribute("role","button");
          const expand=()=>lightbox(item,m);
          player.onclick=expand;
          player.onkeydown=e=>{if(e.key==="Enter"||e.key===" "){e.preventDefault();expand()}};
        }
      }
      if(item.media.width&&item.media.height&&!grid.classList.contains("album")){
        player.width=item.media.width;player.height=item.media.height;
        player.style.aspectRatio=item.media.width+"/"+item.media.height;player.style.height="auto";
      }
      player.onerror=()=>{if(player.hasAttribute("src"))player.replaceWith(button("Загрузить ещё раз",()=>{add();if(!preview)preload()}))};
      slot.replaceChildren(player);
      if(tag==="video"&&!preview){
        const expand=button("⛶",()=>{player.pause();lightbox(item,m)},"expand");
        expand.setAttribute("aria-label","Открыть видео в галерее");slot.append(expand);
      }
      if(preview)player.src=url;else player.dataset.url=url;
    }
    if(item.media.spoiler)slot.append(button("Показать вложение",()=>{add();if(!preview)preload()}));else add();
  }
}
function forwardLabel(el,origin){
  if(!origin)return;
  const box=create("div",null,"origin");
  box.append(create("small",origin.person?"Переслано от":"Переслано из"));
  const label=origin.name+(origin.signature?" · "+origin.signature:"");
  let line=create("b");
  if(origin.chat&&origin.mid){
    line=button("",async()=>{
      const tab=window.open("about:blank","_blank");
      if(tab)tab.opener=null;
      try{
        const link=await api("/api/original/"+origin.chat+"/"+origin.mid);
        if(tab)tab.location.replace(link.url);
        else toast("Браузер заблокировал открытие ссылки");
      }catch{tab?.close();toast("Оригинал недоступен")}
    });
    line.title="Открыть оригинал в Telegram";
  }
  if(origin.avatar)line.append(portrait(origin));
  line.append(label);box.append(line);el.append(box);
}
function captions(host,m){
  const done=new Set();
  for(const p of m.parts||[m]){
    if(!p.body||done.has(p.body))continue;
    host.append(formatted(p));done.add(p.body);
  }
  if(!done.size&&!(m.parts||[m]).some(x=>x.media)){
    const kind={messageCall:"Звонок",messageContact:"Контакт",messageLocation:"Геопозиция",messageForumTopicCreated:"Тема создана",messagePinMessage:"Закреплённое сообщение",messageChatAddMembers:"Новые участники",messageChatDeleteMember:"Участник покинул чат",messageAnimatedEmoji:"Эмодзи"};
    host.append(create("p",kind[m.kind]||"Вложение доступно в Telegram","empty"));
  }
}
function article(m){
  const el=create("article");el.message=m;
  el.dataset.mid=m.mid;el.dataset.first=m.first||m.mid;el.dataset.source=m.source;
  if(m.album&&m.album!=="0")el.dataset.album=m.album;
  const by=create("div",null,"by"),bubble=!news&&!chat?.channel;
  if(news&&m.name)by.append(portrait({id:m.source,name:m.name,avatar:m.avatar}),create("b",m.name));
  if(!news&&chat?.channel)by.append(create("b",chatName(chat)));
  if(bubble){
    el.classList.add("bubble",m.out?"outgoing":"incoming");
    const author=m.author||(m.out?{name:"Вы"}:chat?.group?{name:"Участник"}:chat);
    el.append(portrait(author));
    const label=m.out?(author.id?.startsWith("-")?"Вы · "+author.name:"Вы"):author.name;
    by.append(create("b",label));
    el.setAttribute("aria-label",(m.out?"Исходящее":"Входящее")+" · "+label);
  }
  if(m.signature)by.append(create("small",m.signature));
  const date=new Date(m.published*1000);
  const stamp=create("time",date.toLocaleString("ru",bubble?{hour:"2-digit",minute:"2-digit"}:{day:"numeric",month:"short",hour:"2-digit",minute:"2-digit"}));
  stamp.title=date.toLocaleString("ru");stamp.dateTime=date.toISOString();by.append(stamp);el.append(by);
  forwardLabel(el,m.forwarded);
  if(m.reply)el.append(create("blockquote",m.reply));
  mountMedia(el,m);captions(el,m);
  const footer=create("footer");el.append(footer);
  if((news||chat?.channel)&&!chat?.protected&&!m.out&&m.rateable!==false)actions(footer,m);
  if(!chat?.protected){
    const share=button("Переслать",()=>forwardFrom(m),"forward");
    share.setAttribute("aria-label",m.parts?"Переслать альбом":"Переслать");
    const svg=document.createElementNS("http://www.w3.org/2000/svg","svg");
    svg.setAttribute("viewBox","0 0 24 24");
    const path=document.createElementNS(svg.namespaceURI,"path");
    path.setAttribute("d","M3 20Q4 8 14 8V3l8 8-8 8v-5Q7 14 3 20Z");svg.append(path);
    share.replaceChildren(svg);share.title=share.getAttribute("aria-label");footer.append(share);
  }
  if(!footer.children.length)footer.remove();
  return el;
}

function actions(el,m){
  const foot=create("div",null,"votes");el.append(foot);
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
  if(!sc.clientHeight||!sc.clientWidth||viewer.open||picker.open)return;
  const area=sc.getBoundingClientRect(),h=area.height;
  let videos=0;
  const elements=[...posts.querySelectorAll("[data-url]")].map(el=>({el,r:el.getBoundingClientRect()}));
  const distance=r=>Math.max(0,r.top-area.bottom,area.top-r.bottom);
  for(const {el,r} of elements.sort((a,b)=>distance(a.r)-distance(b.r))){
    const photo=el.tagName==="IMG";
    const ahead=r.top-area.bottom,behind=area.top-r.bottom;
    if(behind>h||ahead>2*h){if(photo||el.paused)unload(el);continue}
    if(!photo&&behind>0&&el.paused)continue;
    if(!photo&&videos++>0&&ahead>0){if(el.paused)unload(el);continue}
    if(!photo)el.preload="auto";
    if(!el.hasAttribute("src"))el.src=el.dataset.url;
  }
}
function canRead(){
  return !document.hidden&&sc.clientWidth>0&&sc.clientHeight>0&&!picker.open&&!viewer.open&&(news||firstReady);
}
function record(){
  if(!canRead()||!document.hasFocus())return;
  const r=sc.getBoundingClientRect();
  for(const el of posts.querySelectorAll("article")){
    const b=el.getBoundingClientRect(),visible=Math.min(b.bottom,r.bottom)-Math.max(b.top,r.top);
    const mid=el.dataset.mid||el.dataset.sponsor;
    const key=el.dataset.source+"/"+mid;
    if(visible<=0||visible<(el.dataset.sponsor?b.height:Math.min(b.height,r.height)*.6)||b.bottom>r.bottom+12)continue;
    if(chat&&!gap&&(el.dataset.sponsor||el.dataset.source===chat.id)&&!lastSeen.has(key)){
      lastSeen.add(key);
      api("/api/visible/"+chat.id+"/"+mid+"?topic="+(topic?.id||0)+(el.message?.parts?"&parts="+el.message.parts.map(x=>x.mid).join(","):""),{}).catch(()=>lastSeen.delete(key));
    }
    if(news&&!marked.has(key)){
      marked.add(key);
      api("/api/decision",{source:el.dataset.source,mid,label:"seen"}).catch(()=>marked.delete(key));
    }
  }
}
function schedule(){
  clearTimeout(settle);clearTimeout(viewTimer);clearTimeout(loadTimer);
  if(!canRead())return;
  settle=setTimeout(preload,85);
  viewTimer=setTimeout(record,1500);
  loadTimer=setTimeout(()=>{
    if(!chat||loading||!canRead())return;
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
  if(!entered||document.hidden||news||picker.open||viewer.open)return;
  refresh().catch(()=>{});
  if(chat&&end&&canRead()&&sc.scrollHeight-sc.clientHeight-sc.scrollTop<150)page("after").catch(()=>{});
},30000);
const picker=ui("picker"),pickerBody=ui("pickerBody"),topicButton=ui("topics");
let topic=null,dialogRun=0;
const icons=new Map(),pendingIcons=new Map();
const photoLoader=new IntersectionObserver(entries=>{
  for(const {target:img,isIntersecting} of entries){
    if(!isIntersecting||!img.isConnected)continue;
    photoLoader.unobserve(img);
    const path=img.dataset.photo;
    if(!pendingIcons.has(path)){
      const hit=icons.get(path);
      if(hit)img.src=hit;
      else pendingIcons.set(path,fetch(path,{cache:"no-store"}).then(async r=>{
        if(!r.ok)throw Error();
        const url=URL.createObjectURL(await r.blob());
        icons.set(path,url);
        while(icons.size>180){
          const k=icons.keys().next().value;
          URL.revokeObjectURL(icons.get(k));icons.delete(k);
        }
        return url;
      }).finally(()=>pendingIcons.delete(path)));
    }
    pendingIcons.get(path)?.then(url=>{if(img.isConnected)img.src=url}).catch(()=>img.remove());
  }
},{rootMargin:"100px"});
function portrait(c){
  const el=create("span",c.saved?"★":Array.from(c.name||"?")[0],"avatar");
  el.setAttribute("aria-hidden","true");
  if(c.avatar&&c.id){
    const img=create("img");img.alt="";img.decoding="async";
    img.dataset.photo="/media/avatar/"+c.id+"/"+c.avatar;
    img.onload=()=>img.classList.add("loaded");
    img.onerror=()=>img.remove();
    el.append(img);photoLoader.observe(img);
  }
  return el;
}
function clearPhotos(parent){
  for(const img of parent.querySelectorAll("[data-photo]"))photoLoader.unobserve(img);
}
function heading(c){
  const old=ui("bar").querySelector(".avatar");
  if(old){clearPhotos(old);old.remove()}
  if(c)ui("bar").insertBefore(portrait(c),ui("bar").querySelector("div"));
}
function chatName(c){return c.saved?"Избранное":c.name}
function pagedList(node,rows,render,key){
  const preserve=key&&node.listKey===key;
  const top=preserve?node.scrollTop:0,extent=preserve?node.childElementCount:0;
  node.listKey=key;
  clearPhotos(node);node.replaceChildren();
  let i=0;
  const next=()=>{
    const chunk=rows.slice(i,i+60);i+=chunk.length;node.append(...chunk.map(render));
  };
  do{next()}while(i<rows.length&&i<extent);
  node.scrollTop=top;
  node.onscroll=()=>{if(i<rows.length&&node.scrollHeight-node.scrollTop-node.clientHeight<360)next()};
}
function dialog(title,back){
  clearTimeout(viewTimer);
  const id=++dialogRun;
  clearPhotos(pickerBody);pickerBody.replaceChildren();ui("dialogTitle").textContent=title;
  ui("goBack").hidden=!back;ui("goBack").onclick=back||null;
  ui("problem").textContent="";
  if(!picker.open)picker.showModal();
  ui("close").focus();
  return id;
}
ui("close").onclick=()=>picker.close();
picker.onclose=()=>{picker.classList.remove("viewer");dialogRun++;clearPhotos(pickerBody);pickerBody.replaceChildren();schedule()};
function warn(e){
  ui("problem").textContent=e.message&&e.message!=="Request failed"?e.message:"Telegram не смог выполнить запрос. Проверь доступ и повтори.";
}
function searchBox(label){
  const input=create("input");input.type="search";input.placeholder=label;input.setAttribute("aria-label",label);
  pickerBody.append(input);input.focus();return input;
}
let forum=null,threadRun=0;
function hideTopics(){
  threadRun++;forum=null;ui("threadPanel").hidden=true;ui("list").classList.remove("drilled");
  if(sendContext)composer.hidden=false;
  ui("search").hidden=false;
}
function selectTopic(){
  for(const b of ui("threads").querySelectorAll("[data-topic]")){
    b.classList.toggle("selected",forum?.id===chat?.id&&Number(b.dataset.topic)===(topic?.id||0));
  }
}
function topics(c,choose,back,browse=false){
  const id=browse?++threadRun:dialog("Темы · "+chatName(c),back);
  const current=()=>id===(browse?threadRun:dialogRun);
  const input=browse?ui("threadSearch"):searchBox("Поиск по темам");
  const list=browse?ui("threads"):create("div",null,"choices");
  if(!browse)pickerBody.append(list);
  input.value="";
  let cursor="",timer,request=0;
  async function load(fresh){
    if(!current())return;
    const stamp=++request;
    if(fresh){
      cursor="";list.replaceChildren();
      if(browse){
        const all=button("Все сообщения группы",()=>choose(null),"allTopics");
        all.dataset.topic="0";list.append(all);
      }
    }
    const more=button("Загружаем темы…",()=>{more.remove();load(false)});more.disabled=true;
    list.append(more);
    try{
      const page=await api("/api/topics/"+c.id+"?query="+encodeURIComponent(input.value)+"&cursor="+cursor);
      if(!current()||stamp!==request)return;
      more.remove();
      for(const t of page.topics){
        if(list.querySelector('[data-topic="'+t.id+'"]'))continue;
        const row=button("",()=>choose(t),"choice");row.dataset.topic=t.id;
        const title=create("b",t.name),text=create("small",t.preview||(t.general?"Общая":"Тема"));
        const status=t.hidden?"Скрытая":t.closed?"Закрыта":"";
        if(status)text.textContent=status+(t.preview?" · "+t.preview:"");
        row.append(create("span",t.general?"#":Array.from(t.name)[0],"avatar"),title,text);
        if(browse){
          if(t.date)row.append(create("time",new Date(t.date*1000).toLocaleTimeString("ru",{hour:"2-digit",minute:"2-digit"})));
          if(t.unread)row.append(create("em",t.unread));
        }
        if(!browse&&t.hidden)row.disabled=true;
        list.append(row);
      }
      cursor=page.next;
      if(cursor){more.disabled=false;more.textContent="Ещё темы";list.append(more)}
      if(!list.querySelector('[data-topic]:not([data-topic="0"])')&&!cursor)list.append(create("p","Темы не найдены","empty"));
      if(browse)selectTopic();
    }catch(e){if(current()&&stamp===request){
      if(browse){more.textContent="Не удалось загрузить темы · Повторить";more.disabled=false}
      else{more.remove();warn(e)}
    }}
  }
  input.oninput=()=>{request++;clearTimeout(timer);timer=setTimeout(()=>load(true),220)};
  load(true);
}
function browseTopics(c){
  forum=c;
  if(c.id!==chat?.id)composer.hidden=true;
  ui("forumName").textContent=c.name;
  ui("list").classList.add("drilled");ui("search").hidden=true;ui("threadPanel").hidden=false;
  if(matchMedia("(max-width:760px)").matches)ui("workspace").classList.remove("opened");
  ui("threadBack").focus();
  topics(c,t=>openChat(c,t,true),null,true);
}
ui("threadBack").onclick=()=>{
  const row=ui("chats").querySelector('[data-cid="'+forum?.id+'"]');
  hideTopics();row?.focus({preventScroll:true});
};
ui("threadPanel").onkeydown=e=>{if(e.key==="Escape"&&!ui("threadSearch").value)ui("threadBack").click()};
topicButton.onclick=()=>browseTopics(chat);
function formatted(m){
  const p=create("p"),text=m.body||"",tokens=m.entities||[];
  const tags={Bold:"b",Italic:"i",Code:"code",Pre:"code",PreCode:"code",Underline:"u",Strikethrough:"s",BlockQuote:"q",ExpandableBlockQuote:"q"};
  const points=[...new Set([0,text.length,...tokens.flatMap(t=>[t.offset,t.offset+t.length])])].sort((a,b)=>a-b);
  for(let i=1;i<points.length;i++){
    const start=points[i-1],end=points[i];
    let node=document.createTextNode(text.slice(start,end));
    for(const t of tokens){
      if(start<t.offset||end>t.offset+t.length)continue;
      const type=t.type["@type"].slice("textEntityType".length);
      let wrap;
      if(tags[type])wrap=create(tags[type]);
      if(type==="Spoiler"){
        wrap=button("",btn=>btn.replaceWith(...btn.childNodes),"spoiler");
        wrap.setAttribute("aria-label","Показать скрытый текст");
      }
      if(type==="Url"||type==="TextUrl"||type==="Mention"){
        const raw=text.slice(t.offset,t.offset+t.length);
        const href=t.type.url||(type==="Mention"?"https://t.me/"+raw.slice(1):raw);
        try{
          const url=new URL(/^[a-z][\w+.-]*:/i.test(href)?href:"https://"+href);
          if(["http:","https:"].includes(url.protocol)){
            wrap=create("a");wrap.href=url.href;wrap.target="_blank";wrap.rel="noreferrer noopener";
            if(type==="TextUrl")wrap.onclick=e=>{if(!confirm("Перейти на "+url.hostname+"?"))e.preventDefault()};
          }
        }catch{}
      }
      if(wrap){wrap.append(node);node=wrap}
    }
    p.append(node);
  }
  return p;
}
function forwardFrom(m,single=false){
  const related=single?[m]:[...posts.querySelectorAll("article[data-mid]")].map(el=>el.message).filter(x=>x?.source===m.source);
  const selected=new Set([m.mid]);
  function selectMore(){
    dialog("Выбери сообщения",()=>destinations());
    const list=create("div",null,"choices");pickerBody.append(list);
    for(const item of related){
      const row=create("label",null,"pickRow"),box=create("input");box.type="checkbox";box.checked=selected.has(item.mid);
      row.append(box,create("span",item.body||item.kind.replace("message","")));
      box.onchange=()=>{
        if(box.checked)selected.add(item.mid);else selected.delete(item.mid);
        next.disabled=!selected.size||selected.size>100;
        next.textContent="Выбрать адресата · "+selected.size;
      };
      list.append(row);
    }
    const next=button("Выбрать адресата · "+selected.size,destinations,"primary");
    next.disabled=!selected.size||selected.size>100;
    pickerBody.append(next);
  }
  async function destinations(){
    const id=dialog("Переслать",null);
    const input=searchBox("Найти канал, группу или чат");
    if(related.length>1)pickerBody.append(button("Выбрать сообщения · "+selected.size,selectMore,"pickMore"));
    const list=create("div",null,"choices");pickerBody.append(list);
    list.append(create("p","Загружаем адресатов…","empty"));
    try{
      const d=await api("/api/chats?folder=targets");
      if(id!==dialogRun)return;
      input.oninput=()=>{
        const text=input.value.trim().toLowerCase();
        const found=d.chats.filter(c=>(chatName(c)+" "+c.name).toLowerCase().includes(text));
        pagedList(list,found,c=>{
          const row=button("",()=>c.forum?topics(c,t=>preview(c,t),destinations):preview(c),"choice");
          row.append(portrait(c),create("b",chatName(c)),create("small",c.forum?"Группа с темами  ›":c.channel?"Канал":c.group?"Группа":c.saved?"Личные заметки":"Чат"));
          return row;
        });
        if(!found.length)list.append(create("p","Ничего не найдено","empty"));
      };
      input.oninput();
    }catch(e){if(id===dialogRun)warn(e)}
  }
  async function preview(c,t){
    const id=dialog("Предпросмотр",()=>c.forum?topics(c,x=>preview(c,x),destinations):destinations());
    const payload={source:m.source,mids:related.filter(item=>selected.has(item.mid)).flatMap(item=>(item.parts||[item]).map(x=>x.mid)),target:c.id,topic:t?.id||0};
    if(single)payload.single=true;
    pickerBody.append(create("p","Проверяем права и оригиналы…","empty"));
    try{
      const data=await api("/api/forward/preview",payload);
      if(id!==dialogRun)return;
      const target=create("div",null,"choice");
      target.append(portrait(c),create("b",data.target+(data.topic?" → "+data.topic:"")),create("small","Отправитель · "+data.sender));
      const list=create("div",null,"choices preview");
      list.append(create("small","Из чата · "+data.source));
      for(const item of data.items){
        const box=create("article");
        forwardLabel(box,item.forwarded);mountMedia(box,item,true);captions(box,item);list.append(box);
      }
      const oneAlbum=data.items.length===1&&data.items[0].parts;
      const send=button(oneAlbum?"Переслать альбом · "+data.count:"Переслать · "+data.items.length,async()=>{
        if(send.disabled)return;
        send.disabled=true;ui("goBack").hidden=true;
        send.textContent="Отправляем…";
        let response;
        try{
          response=await api("/api/forward/confirm",{ticket:data.ticket});
          for(let j=0;j<10&&response.states.some(s=>s==="pending"||s==="checking");j++){
            await new Promise(r=>setTimeout(r,900));
            response=await api("/api/forward/status",{ticket:data.ticket});
          }
        }catch(e){
          if(id===dialogRun){
            send.textContent="Отправка остановлена";
            if(e.status===409)warn(e);
            else ui("problem").textContent="Нет подтверждения. Перед повтором проверь чат адресата.";
          }
          return;
        }
        const n=response.states.filter(s=>s==="sent").length;
        if(n===data.count){if(id===dialogRun)picker.close();toast("Переслано · "+n);return}
        if(id===dialogRun){
          send.textContent="Подтверждено "+n+" из "+data.count;
          ui("problem").textContent=response.states.map((s,i)=>(i+1)+" — "+(s==="sent"?"отправлено":s==="failed"?"не отправлено":"проверь чат")).join(", ");
        }
      },"primary");
      pickerBody.replaceChildren(target,list,send);
    }catch(e){if(id===dialogRun){pickerBody.replaceChildren();warn(e)}}
  }
  return destinations();
}

const composer=ui("composer"),inputText=ui("messageText"),sendText=ui("sendText");
const drafts=new Map();
let sendContext=null;
function resizeText(){
  inputText.style.height="auto";
  inputText.style.height=Math.min(inputText.scrollHeight,160)+"px";
  sendText.disabled=!sendContext||sendContext.draft.busy||!inputText.value.trim();
}
async function prepareComposer(id,c,tid){
  if(c.forum&&!tid)return;
  const address={target:c.id,topic:tid};
  const key=c.id+"/"+tid;
  try{
    const data=await api("/api/compose",address);
    if(epoch!==id||!data.stamp)return;
    const draft=drafts.get(key)||{text:""};
    sendContext={address,key,draft,data,id};
    const atBottom=sc.scrollHeight-sc.scrollTop-sc.clientHeight<8;
    composer.hidden=!!forum&&forum.id!==c.id;
    inputText.value=draft.text;
    inputText.readOnly=!!draft.busy;
    inputText.placeholder=c.channel?"Публикация…":"Сообщение…";
    ui("senderName").textContent="Отправитель · "+data.sender+" → "+[data.target||chatName(c),data.topic].filter(Boolean).join(" / ");
    ui("sendInfo").textContent=draft.notice||"";
    resizeText();if(atBottom)sc.scrollTop=sc.scrollHeight;
  }catch(e){
    if(epoch!==id)return;
    if(e.status===409){ui("desc").textContent=e.message;return}
    composer.hidden=false;inputText.readOnly=true;inputText.value="";sendText.disabled=true;ui("senderName").textContent="";
    ui("sendInfo").replaceChildren(button("Повторить проверку прав",()=>prepareComposer(id,c,tid)));
  }
}
inputText.oninput=()=>{
  if(!sendContext)return;
  const {key,draft}=sendContext;
  draft.text=inputText.value;draft.request=null;draft.notice="";
  ui("sendInfo").textContent="";
  if(draft.text)drafts.set(key,draft);else drafts.delete(key);
  resizeText();
};
inputText.onkeydown=e=>{
  if(e.key==="Enter"&&!e.shiftKey&&!e.isComposing){e.preventDefault();if(!sendText.disabled&&!e.repeat)composer.requestSubmit()}
};
composer.onsubmit=async e=>{
  e.preventDefault();
  const ctx=sendContext;
  if(!ctx||composer.hidden||ctx.draft.busy||!ctx.draft.text.trim())return;
  const {draft,key,address,data}=ctx;
  if(Array.from(draft.text).length>data.limit){ui("sendInfo").textContent="Лимит сообщения · "+data.limit;return}
  draft.busy=true;inputText.readOnly=true;sendText.disabled=true;
  ui("sendInfo").textContent="Отправляем…";
  draft.request??=crypto.randomUUID().replaceAll("-","");
  let success=false;
  try{
    let result=await api("/api/send",{...address,stamp:data.stamp,text:draft.text,request_id:draft.request});
    const ticket=result.ticket;
    for(let i=0;i<12&&["pending","checking"].includes(result.states[0]);i++){
      await new Promise(r=>setTimeout(r,800));
      result=await api("/api/forward/status",{ticket});
    }
    success=result.states[0]==="sent";
    if(success){
      draft.text="";draft.request=null;draft.notice="";drafts.delete(key);
    }else if(result.states[0]==="failed"){
      draft.request=null;draft.notice="Telegram отклонил отправку. Текст сохранён.";
    }else draft.notice="Нет подтверждения. Проверь чат перед повтором.";
  }catch(e){
    draft.notice=e.status===409?e.message:"Нет подтверждения. Проверь чат перед повтором.";
  }finally{
    draft.busy=false;
    if(sendContext?.draft===draft){
      ui("sendInfo").textContent=draft.notice||"✓ Отправлено";
      inputText.readOnly=false;inputText.value=draft.text;resizeText();inputText.focus();
      if(success&&sc.scrollHeight-sc.scrollTop-sc.clientHeight<200&&!loading){
        const current=epoch;
        page("after").then(()=>{if(epoch===current)sc.scrollTop=sc.scrollHeight}).catch(error);
      }
    }
  }
};
const viewer=ui("viewer"),canvas=ui("canvas");
let gallery=null;
function lightbox(item,post){
  clearTimeout(viewTimer);
  const context=new Map(),items=new Map();
  for(const node of posts.querySelectorAll("article[data-mid]")){
    const m=node.message;
    if(m?.source!==item.source)continue;
    for(const part of m.parts||[m]){
      if(!/^(image|video)\//.test(part.media?.mime))continue;
      context.set(part.mid,m);
      if(!news||m===post)items.set(part.mid,part);
    }
  }
  const keys=[...items.keys()];
  gallery={context,items,source:item.source,tid:topic?.id||0,edge:[keys[0],keys.at(-1)],done:[false,false],revealed:new Set([item.mid])};
  viewer.showModal();showMedia(item);
}
function showMedia(item){
  const g=gallery;
  g.item=item;
  ui("mediaStatus").textContent="";
  const m=g.context.get(item.mid)||item;
  const video=item.media.mime.startsWith("video");
  const show=()=>{
    g.revealed.add(item.mid);
    const el=create(video?"video":"img");
    if(video){el.controls=true;el.playsInline=true;el.preload="metadata"}
    else el.alt="Фотография";
    el.onerror=()=>{if(el.isConnected)canvas.replaceChildren(button("Загрузить ещё раз",show))};
    el.src="/media/"+item.source+"/"+item.mid;
    canvas.replaceChildren(el);
  };
  canvas.querySelector("video")?.pause();
  if(item.media.spoiler&&!g.revealed.has(item.mid))canvas.replaceChildren(button("Показать вложение",show));else show();
  const name=m.forwarded?.name||m.name||(chat?.channel?chat.name:m.author?.name)||(m.out?"Вы":chat?.name);
  const date=new Date(item.published*1000).toLocaleString("ru",{day:"numeric",month:"short",hour:"2-digit",minute:"2-digit"});
  const group=m.parts?.length?" · "+(m.parts.findIndex(p=>p.mid===item.mid)+1)+" из "+m.parts.length:"";
  ui("mediaMeta").replaceChildren(create("b",(video?"Видео":"Фотография")+group),create("small",[name,date].filter(Boolean).join(" · ")));
  const caption=item.body?item:(m.parts||[m]).find(p=>p.body);
  ui("caption").replaceChildren(...(caption?[formatted(caption)]:[]));
  const save=ui("saveMedia");
  save.hidden=!!chat?.protected||!item.saveable;
  save.href="/media/download/"+item.source+"/"+item.mid+"?topic="+g.tid;
  ui("shareMedia").hidden=!!chat?.protected;
  updateArrows(g);
}
function adjacent(g,side){
  const ids=[...g.items.keys()].sort((a,b)=>Number(a)-Number(b));
  return g.items.get(ids[ids.indexOf(g.item.mid)+(side?1:-1)]);
}
function updateArrows(g){
  [ui("prevMedia"),ui("nextMedia")].forEach((el,i)=>{
    el.disabled=!!g.busy||!!(g.done[i]&&!adjacent(g,i));
  });
}
async function moveMedia(side){
  const g=gallery;
  if(!g||g.busy)return;
  g.busy=true;updateArrows(g);
  try{
    let next=adjacent(g,side);
    for(let page=0;page<5&&!next&&!g.done[side];page++){
      const anchor=g.edge[side];
      ui("mediaStatus").textContent="Поиск вложений…";
      const data=await api("/api/gallery/"+g.source+"/"+anchor+"?newer="+side+"&topic="+g.tid+(!side&&g.inclusive?"&inclusive=true":""));
      if(g!==gallery)return;
      if(!side)g.inclusive=data.inclusive;
      for(const x of data.items)if(!g.items.has(x.mid))g.items.set(x.mid,x);
      const cursor=data.cursor;
      if(!cursor||(side?Number(cursor)<=Number(anchor):Number(cursor)>=Number(anchor)))g.done[side]=true;
      else g.edge[side]=cursor;
      next=adjacent(g,side);
    }
    if(next)showMedia(next);
    else if(!g.done[side])ui("mediaStatus").textContent="Нажми стрелку ещё раз, чтобы продолжить поиск";
    else ui("mediaStatus").textContent=side?"Последнее вложение":"Первое вложение";
  }catch{
    if(g===gallery)ui("mediaStatus").textContent="Не удалось загрузить. Повтори попытку.";
  }finally{g.busy=false;if(g===gallery)updateArrows(g)}
}
ui("prevMedia").onclick=()=>moveMedia(0);
ui("nextMedia").onclick=()=>moveMedia(1);
ui("exitMedia").onclick=()=>viewer.close();
ui("shareMedia").onclick=()=>{
  const item=gallery.item;
  viewer.close();forwardFrom(item,true).catch(error);
};
viewer.onclose=()=>{
  if(viewer.open)return;
  gallery=null;canvas.querySelector("video")?.pause();canvas.replaceChildren();schedule();
};
viewer.onkeydown=e=>{
  if(e.target.tagName==="VIDEO")return;
  if(e.key==="ArrowLeft"||e.key==="ArrowRight"){e.preventDefault();moveMedia(e.key==="ArrowRight"?1:0)}
};
let touch;
canvas.ontouchstart=e=>{touch=e.touches.length===1?e.touches[0]:null};
canvas.ontouchend=e=>{
  if(!touch)return;
  const point=e.changedTouches[0],dx=point.clientX-touch.clientX,dy=point.clientY-touch.clientY;
  if(Math.abs(dx)>55&&Math.abs(dx)>Math.abs(dy)*1.6)moveMedia(dx<0?1:0);
  touch=null;
};
boot().catch(error);
