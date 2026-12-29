"use strict";
const portal=(()=>{
  const root=document.documentElement,enabled=root.classList.contains("public");
  let token="",view="",hiddenAt=0,lastAction=0,guard=0,loggingOut=false;
  const active=new AbortController();
  function authorize(options){
    if(!token)throw Object.assign(new Error("Locked"),{status:401});
    Object.assign(options.headers,{"X-Hub":"1","X-Window":token});
    options.signal=active.signal;
  }
  function media(path,topic){
    if(topic!=null)path+=(path.includes("?")?"&":"?")+"topic="+topic;
    return enabled?path+(path.includes("?")?"&":"?")+"view="+view:path;
  }
  async function call(action,data){
    const opts={cache:"no-store",headers:{"X-Hub":"1","X-Window":token}};
    if(data!==undefined){
      opts.method="POST";opts.headers["Content-Type"]="application/json";
      opts.body=JSON.stringify(data);
    }
    opts.keepalive=action==="lock"||action==="sleep";
    const res=await fetch("/access/"+action,opts);
    if(!res.ok)throw Object.assign(new Error("Access"),{status:res.status});
    return res.json();
  }
  function cover(){
    root.classList.add("locked");
    document.querySelectorAll("audio,video").forEach(el=>el.pause());
  }
  function exit(action="lock"){
    if(loggingOut)return;
    loggingOut=true;cover();active.abort();
    if(action==="logout"){
      const gate=ui("gate"),box=create("section");
      gate.replaceChildren(box);
      async function attempt(){
        box.replaceChildren(create("p","Завершаем сеанс…"));
        try{await call("logout",{});location.replace("/")}
        catch(e){
          if(e.status===401){location.replace("/");return}
          box.replaceChildren(create("p","Выход не подтверждён. Проверь соединение."),
            button("Повторить выход",attempt,"enter"));
        }
      }
      return attempt();
    }
    const done=call(action,{}).catch(()=>{});
    token=view="";
    Promise.race([done,new Promise(r=>setTimeout(r,1200))]).then(()=>location.replace("/"));
  }
  async function check(action){
    const seq=++guard;
    try{
      await call(action,{});
      if(seq===guard&&!document.hidden&&!loggingOut){
        hiddenAt=0;root.classList.remove("locked");
      }
    }catch{exit()}
  }
  function watch(){
    function hide(){
      if(!token||hiddenAt)return;
      guard++;hiddenAt=Date.now();cover();
      call("sleep",{}).catch(()=>{});
    }
    function show(){
      if(!hiddenAt||document.hidden)return;
      if(Date.now()-hiddenAt>=300000)return exit();
      check("resume");
    }
    document.addEventListener("visibilitychange",()=>document.hidden?hide():show());
    window.addEventListener("pagehide",hide);
    window.addEventListener("pageshow",show);
    for(const event of ["pointerdown","keydown","wheel","touchmove","scroll"]){
      document.addEventListener(event,e=>{
        if(!e.isTrusted||hiddenAt||document.hidden||Date.now()-lastAction<12000)return;
        lastAction=Date.now();check("active");
      },{capture:true,passive:true});
    }
    setInterval(()=>{
      if(!hiddenAt&&!document.hidden&&!loggingOut)check("check");
    },30000);
    if(document.hidden)hide();
  }
  function field(form,name,label,type,autocomplete,min=1,max=512){
    const row=create("label",label),input=create("input");
    input.name=name;input.type=type;input.required=true;
    input.autocomplete=autocomplete;input.minLength=min;input.maxLength=max;
    input.autocapitalize="none";input.spellcheck=false;
    if(max===6){input.inputMode="numeric";input.pattern="[0-9]{6}"}
    row.append(input);form.append(row);return input;
  }
  function pin(form,name="pin",label="PIN-код · 6 цифр"){
    return field(form,name,label,"password","off",6,6);
  }
  function submit(form,label,fn){
    const send=create("button",label,"enter"),issue=create("div",null,"issue");
    issue.setAttribute("role","alert");send.type="submit";
    form.append(send,issue);
    form.onsubmit=async e=>{
      e.preventDefault();if(send.disabled)return;
      send.disabled=true;issue.textContent="";
      try{await fn(Object.fromEntries(new FormData(form)))}
      catch(e){
        issue.textContent=e.status===429?"Слишком много попыток. Подожди и повтори.":
          e.status===409?"Время настройки истекло. Открой её заново.":
          !e.status?"Нет связи. Проверь подключение и повтори.":"Проверь введённые данные и попробуй ещё раз.";
      }finally{send.disabled=false}
    };
  }
  async function begin(ready){
    ui("pilotReport").hidden=true;
    const gate=ui("gate"),wrap=create("section"),img=create("img");
    img.src="/icon-180.png";img.alt="";
    wrap.append(img,create("h1","Telegram Hub"));gate.replaceChildren(wrap);
    let mode;
    try{({mode}=await call("state"))}
    catch{wrap.append(button("Повторить подключение",()=>location.reload(),"enter"));return}
    // Per-document binding, never persisted in browser storage.
    const client=Array.from(crypto.getRandomValues(new Uint8Array(32)),n=>n.toString(16).padStart(2,"0")).join("");
    const steps=["full","code","pin"].slice(["full","code","pin"].indexOf(mode));
    const progress=create("p",null,"signinStep");
    progress.setAttribute("aria-live","polite");
    wrap.append(progress);
    function show(step,challenge="",notice=""){
      const pos=steps.indexOf(step);
      if(pos<0)return location.reload();
      progress.hidden=steps.length===1;
      progress.textContent="Шаг "+(pos+1)+" из "+steps.length;
      const form=create("form",null,"credentials");
      if(step==="full"){
        field(form,"login","Логин","text","username",1,96);
        field(form,"password","Пароль","password","current-password");
      }else if(step==="code"){
        const otp=field(form,"code","Код Google Authenticator","text","one-time-code",6,6);
        const toggle=button("Использовать резервный код",()=>{
          if(form.querySelector(".enter").disabled)return;
          const backup=otp.maxLength===6;
          otp.minLength=0;
          otp.maxLength=backup?24:6;
          otp.minLength=otp.maxLength;
          otp.pattern=backup?"[0-9a-f]{24}":"[0-9]{6}";
          otp.inputMode=backup?"text":"numeric";otp.value="";
          otp.parentElement.firstChild.textContent=backup?"Резервный код":"Код Google Authenticator";
          toggle.textContent=backup?"Использовать Google Authenticator":"Использовать резервный код";
          form.querySelector(".issue").textContent="";
          otp.focus();
        },"alternate");
        form.append(toggle);
      }else{
        const input=pin(form);
        // Keep an extra character so an oversized paste cannot become a valid PIN.
        input.maxLength=7;
        const autoSubmit=()=>{
          if(form.isConnected&&/^[0-9]{6}$/.test(input.value))form.requestSubmit();
        };
        input.addEventListener("input",autoSubmit);
        input.addEventListener("change",autoSubmit);
      }
      const label=step==="full"?"Войти":step==="code"?"Подтвердить":"Разблокировать";
      submit(form,label,async data=>{
        if(!form.isConnected)return;
        const pinInput=step==="pin"?form.elements.pin:null;
        if(pinInput){
          if(!/^[0-9]{6}$/.test(data.pin))return;
          pinInput.value="";
          pinInput.readOnly=true;
        }
        let response;
        try{
          response=await call("unlock",{...data,step,client,...(challenge?{challenge}:{})});
        }catch(e){
          if(e.status===409){
            const current=await call("state");
            if(current.mode!==mode)return location.reload();
            form.reset();
            return show(mode,"","Время входа истекло. Начни заново.");
          }
          if(e.status===401){
            const input=form.elements[step==="full"?"password":step];
            if(pinInput)pinInput.readOnly=false;
            input.value="";input.focus();
            form.querySelector(".issue").textContent=step==="full"?"Проверь логин и пароль.":
              step==="pin"?"Неверный PIN. Попробуй ещё раз.":"Проверь код и попробуй ещё раз.";
            return;
          }
          throw e;
        }finally{
          if(pinInput)pinInput.readOnly=false;
        }
        form.reset();
        if(response.step)return show(response.step,response.challenge);
        if(!response.window||!response.view)return location.reload();
        token=response.window;view=response.view;
        gate.replaceChildren();root.classList.remove("locked");
        watch();await ready();
      });
      wrap.querySelector("form")?.remove();
      wrap.append(form);
      form.querySelector(".issue").textContent=notice;
      form.querySelector("input").focus({preventScroll:true});
    }
    show(mode);
  }
  async function devices(){
    const id=dialog("Устройства");
    const list=create("div",null,"appearanceBody");
    pickerBody.append(list);
    const draw=rows=>{
      if(id!==dialogRun)return;
      list.replaceChildren();
      for(const item of rows){
        const row=create("div",null,"device");
        row.append(create("b",item.name+(item.current?" · это устройство":"")),
           create("small",new Date(item.used*1000).toLocaleString("ru")));
        if(!item.current)row.append(button("Завершить",()=>revoke(item.id),"prefLink"));
        list.append(row);
      }
      if(rows.length>1)list.append(button("Завершить все остальные",()=>revoke("others"),"prefLink"));
      list.append(button("Выйти на этом устройстве",()=>exit("logout"),"prefLink"));
    };
    async function revoke(target){draw((await call("revoke?target="+target,{})).devices)}
    draw((await call("devices",{})).devices);
  }
  async function setup(){
    const id=dialog("Защита веб-доступа");
    const start=await api("/api/protection/start",{});
    if(id!==dialogRun)return;
    const form=create("form",null,"credentials setup");
    if(start.configured){
      form.append(create("p","При смене защиты все устройства выйдут из приложения."));
      field(form,"old_password","Текущий пароль","password","current-password");
      pin(form,"old_pin","Текущий PIN");
      field(form,"old_code","Текущий код или резервный код","text","one-time-code",6,24);
    }
    field(form,"login","Логин","text","username",1,96);
    field(form,"password","Новый пароль · от 14 символов","password","new-password",14);
    pin(form);pin(form,"repeat","Повтори PIN");
    const qr=create("img");
    const url=URL.createObjectURL(new Blob([Uint8Array.from(atob(start.qr),c=>c.charCodeAt(0))],{type:"image/png"}));
    qr.alt="QR для Google Authenticator";qr.src=url;
    qr.onload=()=>URL.revokeObjectURL(url);
    form.append(create("p","Отсканируй QR в Google Authenticator. На настройку есть 10 минут."),qr);
    field(form,"code","Код новой записи","text","one-time-code",6,6);
    submit(form,"Сохранить и получить резервные коды",async data=>{
      if(data.pin!==data.repeat){form.querySelector(".issue").textContent="PIN-коды не совпали.";return}
      const result=await api("/api/protection/finish",data);
      form.reset();
      form.replaceChildren(create("h2","Доступ настроен"),create("p","Сохрани одноразовые коды в менеджере паролей. Повторно их показать нельзя."),
        create("pre",result.codes.join("\n")),button("Готово",()=>picker.close(),"enter"));
      form.scrollTop=0;
    });
    pickerBody.append(form);
  }
  function settings(wrap){
    if(enabled)wrap.append(button("Заблокировать",()=>exit(),"prefLink"),button("Устройства и выход",devices,"prefLink"));
    else wrap.append(button("Настроить веб-доступ",setup,"prefLink"));
  }
  return {enabled,media,authorize,begin,settings};
})();
