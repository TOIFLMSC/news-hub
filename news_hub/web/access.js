"use strict";
const portal=(()=>{
  const root=document.documentElement,enabled=root.classList.contains("public");
  const lockMs=300000;
  let token="",view="",phase=0,loggingOut=false,resumeTimer=0;
  let active=new AbortController(),recheck,refreshDevices;
  const receipts=new AbortController();
  function authorize(options,path){
    if(!token)throw Object.assign(new Error("Locked"),{status:401});
    if(root.classList.contains("locked"))throw new DOMException("Window suspended","AbortError");
    Object.assign(options.headers,{"X-Hub":"1","X-Window":token});
    const id=phase;
    options.signal=(path==="/api/decision"||path==="/api/pilot/time"?receipts:active).signal;
    return ()=>recheck(id);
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
    if(action==="visible"||action==="resume")opts.signal=AbortSignal.timeout(10000);
    const res=await fetch("/access/"+action,opts);
    if(!res.ok)throw Object.assign(new Error("Access"),{status:res.status});
    return res.json();
  }
  function cover(){
    clearTimeout(resumeTimer);
    root.classList.add("locked");
    active.abort();
    document.querySelectorAll("audio,video").forEach(el=>el.pause());
  }
  function exit(action="lock"){
    if(loggingOut)return;
    loggingOut=true;cover();receipts.abort();
    if(action==="logout"){
      document.querySelectorAll("dialog[open]").forEach(dialog=>dialog.close());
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
  function watch(ready){
    let hiddenAt=null,lastAction=0,verifiedAt=Date.now(),timer=0,probe=0;
    const gate=ui("gate");
    const current=id=>phase===id&&!document.hidden&&!loggingOut;
    async function check(action,retryUntil=0){
      const id=phase,started=Date.now(),seq=++probe;
      if(!current(id))return;
      if(retryUntil){
        // A stalled request can outlive the remaining sleep lease. Supersede it once.
        resumeTimer=setTimeout(()=>{
          if(current(id)&&seq===probe&&Date.now()<retryUntil)check(action);
        },Math.min(250,(retryUntil-started)/2));
      }
      try{
        await call(action,{phase:id});
        if(!current(id)||seq!==probe)return;
        clearTimeout(resumeTimer);
        verifiedAt=started;
        if(root.classList.contains("locked")){
          active=new AbortController();
          gate.replaceChildren();
          root.classList.remove("locked");
          if(ready){ready();ready=null}
          else{
            refreshDevices?.();
            window.dispatchEvent(new Event("hubresume"));
          }
        }
        timer=setTimeout(()=>check("visible"),30000);
      }catch(e){
        if(!current(id)||seq!==probe)return;
        clearTimeout(resumeTimer);
        if(e.status===401||e.status===403)return exit();
        // One immediate retry can still reach the server before the sleep deadline.
        if(Date.now()<retryUntil&&(e.name==="TypeError"||e.name==="TimeoutError")){
          return check(action);
        }
        if(Date.now()-verifiedAt>=lockMs)cover();
        if(root.classList.contains("locked")){
          const box=create("section");
          box.append(create("p","Проверяем доступ. Ждём подключения…"));
          gate.replaceChildren(box);
        }
        timer=setTimeout(()=>check(action),5000);
      }
    }
    recheck=id=>{
      if(!current(id)||root.classList.contains("locked"))return;
      clearTimeout(timer);
      cover();
      check("visible");
    };
    function hide(){
      if(!token||hiddenAt!==null||loggingOut)return;
      clearTimeout(timer);
      hiddenAt=Date.now();cover();
      call("sleep",{phase:++phase}).catch(()=>{});
    }
    function show(){
      if(hiddenAt===null||document.hidden||loggingOut)return;
      const elapsed=Date.now()-hiddenAt;
      if(elapsed<0||elapsed>=lockMs)return exit();
      const retryUntil=lockMs-elapsed<=5000?hiddenAt+lockMs:0;
      hiddenAt=null;phase++;
      check("resume",retryUntil);
    }
    document.addEventListener("visibilitychange",()=>document.hidden?hide():show());
    window.addEventListener("pagehide",hide);
    window.addEventListener("pageshow",show);
    for(const event of ["pointerdown","keydown","wheel","touchmove","scroll"]){
      document.addEventListener(event,e=>{
        if(!e.isTrusted||root.classList.contains("locked")||document.hidden||
            Date.now()-lastAction<12000)return;
        const id=phase;
        lastAction=Date.now();
        call("active",{phase:id}).catch(e=>{
          if(e.status===401||e.status===403)recheck(id);
        });
      },{capture:true,passive:true});
    }
    if(document.hidden)hide();
    else check("visible");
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
  function keypad(form){
    form.classList.add("keypad");
    form.tabIndex=-1;
    form.setAttribute("aria-label","PIN-код · 6 цифр");
    const input=create("input"),dots=create("div",null,"pinDots"),keys=create("fieldset");
    input.name="pin";input.type="hidden";
    dots.setAttribute("role","status");
    for(let i=0;i<6;i++)dots.append(create("span"));
    function draw(){
      const n=input.value.length;
      dots.setAttribute("aria-label",n+" из 6 цифр");
      Array.from(dots.children).forEach((dot,i)=>{
        dot.classList.toggle("filled",i<n);
        dot.classList.toggle("current",i===n&&!keys.disabled);
      });
    }
    function enter(key){
      if(keys.disabled||!form.isConnected)return;
      form.querySelector(".issue").textContent="";
      input.value=key==="Backspace"?input.value.slice(0,-1):input.value+key;
      draw();
      if(input.value.length===6)form.requestSubmit();
    }
    for(const digit of "1234567890")keys.append(button(digit,()=>enter(digit)));
    const remove=button("",()=>enter("Backspace"),"pinDelete");
    remove.setAttribute("aria-label","Удалить последнюю цифру");
    remove.innerHTML='<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M8 4h12a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H8l-7-8 7-8Z M11 9l6 6m0-6-6 6"/></svg>';
    keys.append(remove);
    form.append(input,dots,keys);
    form.onkeydown=e=>{
      if(e.ctrlKey||e.metaKey||e.altKey||!/^([0-9]|Backspace)$/.test(e.key))return;
      e.preventDefault();
      if(!e.repeat)enter(e.key);
    };
    form.onpaste=e=>{
      e.preventDefault();
      const value=e.clipboardData.getData("text");
      if(/^[0-9]{6}$/.test(value)&&!keys.disabled){
        input.value=value;draw();form.requestSubmit();
      }
    };
    draw();
    return busy=>{
      keys.disabled=busy;
      input.value="";draw();
      if(!busy)form.focus({preventScroll:true});
    };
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
    let signinPhase=0;
    document.addEventListener("visibilitychange",()=>{if(document.hidden)signinPhase++});
    window.addEventListener("pagehide",()=>signinPhase++);
    function show(step,challenge="",notice=""){
      const pos=steps.indexOf(step);
      if(pos<0)return location.reload();
      progress.hidden=steps.length===1;
      progress.textContent="Шаг "+(pos+1)+" из "+steps.length;
      const form=create("form",null,"credentials");
      let keypadBusy;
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
      }else if(matchMedia("(any-pointer: coarse)").matches){
        keypadBusy=keypad(form);
      }else{
        const input=pin(form);
        // Keep an extra character so an oversized paste cannot become a valid PIN.
        input.maxLength=7;
        const autoSubmit=()=>{
          if(form.isConnected&&/^[0-9]{6}$/.test(input.value))form.requestSubmit();
        };
        input.addEventListener("input",autoSubmit);
        input.addEventListener("change",autoSubmit);
        input.onpaste=e=>{
          if(!/^[0-9]{1,6}$/.test(e.clipboardData.getData("text")))e.preventDefault();
        };
      }
      const label=step==="full"?"Войти":step==="code"?"Подтвердить":"Разблокировать";
      submit(form,label,async data=>{
        if(!form.isConnected)return;
        const started=signinPhase;
        const pinInput=step==="pin"?form.elements.pin:null;
        if(pinInput){
          if(!/^[0-9]{6}$/.test(data.pin))return;
          pinInput.value="";
          pinInput.readOnly=true;
          keypadBusy?.(true);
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
            input.value="";if(!keypadBusy)input.focus();
            form.querySelector(".issue").textContent=step==="full"?"Проверь логин и пароль.":
              step==="pin"?"Неверный PIN. Попробуй ещё раз.":"Проверь код и попробуй ещё раз.";
            return;
          }
          throw e;
        }finally{
          if(pinInput){
            pinInput.readOnly=false;
            keypadBusy?.(false);
            if(!keypadBusy&&form.isConnected)pinInput.focus({preventScroll:true});
          }
        }
        form.reset();
        if(response.step)return show(response.step,response.challenge);
        if(!response.window||!response.view)return location.reload();
        token=response.window;view=response.view;
        if(started!==signinPhase||document.hidden)return exit();
        gate.replaceChildren();
        watch(ready);
      });
      wrap.querySelector("form")?.remove();
      wrap.append(form);
      form.querySelector(".issue").textContent=notice;
      if(keypadBusy)form.querySelector(".enter").hidden=true;
      (keypadBusy?form:form.querySelector("input")).focus({preventScroll:true});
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
    let seq=0;
    async function load(target){
      if(id!==dialogRun)return;
      const started=phase,request=++seq;
      try{
        const rows=await call(target?"revoke?target="+target:"devices",{});
        if(started===phase&&request===seq)draw(rows.devices);
        else if(target&&!root.classList.contains("locked"))await load();
      }catch(e){
        if(started!==phase||request!==seq||id!==dialogRun)return;
        if(e.status===401)return recheck(started);
        error(e);
      }
    }
    function revoke(target){return load(target)}
    refreshDevices=()=>load();
    await load();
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
