// Chrome with intercepted assets and synthetic access, including delayed responses.
const {chromium}=require("playwright");
const assert=require("node:assert/strict");
const {readFileSync}=require("node:fs");

async function fixture(browser,width,height,touch){
  const page=await browser.newPage({viewport:{width,height},isMobile:touch,hasTouch:touch});
  page.setDefaultTimeout(4000);
  const errors=[],calls=[],hold=new Map(),fail=new Map();
  page.on("pageerror",e=>errors.push(e.message));
  await page.addInitScript(()=>{
    let now=Date.now();
    Date.now=()=>now;
    window.advance=ms=>now+=ms;
    const timeout=window.setTimeout;
    window.setTimeout=(fn,ms,...args)=>{
      if(ms===30000||ms===5000){
        window.heartbeat=fn;
        return timeout(()=>{},3600000);
      }
      return timeout(fn,ms,...args);
    };
    window.background=hidden=>{
      Object.defineProperty(document,"hidden",{value:hidden,configurable:true});
      document.dispatchEvent(new Event("visibilitychange"));
    };
  });
  await page.route("**/*",async route=>{
    const req=route.request(),url=new URL(req.url()),path=url.pathname;
    if(url.origin!=="https://fixture.invalid")return route.abort();
    if(path==="/"){
      const body=readFileSync("news_hub/web/index.html","utf8")
        .replace('<html lang="ru">','<html lang="ru" class="locked public">');
      return route.fulfill({contentType:"text/html",body});
    }
    if(["/reader.js","/reader.css","/favicon.svg","/access.js","/access.css","/icon-180.png"].includes(path))
      return route.fulfill({path:"news_hub/web"+path});
    if(path==="/access/state")return route.fulfill({json:{mode:"pin"}});
    if(path.startsWith("/access/")){
      const action=path.split("/").pop();
      calls.push({action,...req.postDataJSON()});
      if(hold.has(action))await hold.get(action);
      if(fail.has(action)){
        const failures=fail.get(action);
        const status=Array.isArray(failures)?failures.shift():failures;
        if(!Array.isArray(failures)||!failures.length)fail.delete(action);
        return status?route.fulfill({status,json:{}}):route.abort("failed");
      }
      if(action==="unlock"){
        if(req.postDataJSON().pin!=="005678")return route.fulfill({status:401,json:{}});
        return route.fulfill({json:{window:"token",view:"media"}});
      }
      if(action==="devices"||action==="revoke")return route.fulfill({json:{
        devices:[{id:"other",name:"Другое устройство",used:1}]
      }});
      return route.fulfill({json:{}});
    }
    if(path==="/api/auth")return route.fulfill({json:{state:"ready",connection:"Ready",sources:0}});
    if(path==="/api/decision"||path==="/api/pilot/time"){
      const action=path.split("/").pop();
      calls.push({action,...req.postDataJSON()});
      if(hold.has(action))await hold.get(action);
      if(fail.has(action)){
        fail.delete(action);
        return route.fulfill({status:401,json:{}});
      }
    }
    return route.fulfill({json:{folders:{},chats:[],total:0}});
  });
  await page.goto("https://fixture.invalid/");
  const delay=action=>{
    let release;
    hold.set(action,new Promise(resolve=>release=resolve));
    return ()=>{hold.delete(action);release()};
  };
  const count=action=>calls.filter(c=>c.action===action).length;
  const waitFor=async (action,n)=>{
    for(let i=0;i<100&&count(action)<n;i++)await page.waitForTimeout(10);
    assert.equal(count(action),n,action);
  };
  const close=async()=>{await page.close();assert.deepEqual(errors,[])};
  return {page,delay,fail,count,waitFor,close};
}

async function keypad(browser,width,height){
  const {page,delay,fail,count,waitFor,close}=await fixture(browser,width,height,true);
  const digit=n=>page.getByRole("button",{name:n,exact:true}).tap();
  const dots=page.locator(".pinDots .filled");
  await page.locator(".keypad").waitFor();
  if(width===1280)await page.emulateMedia({colorScheme:"dark"});
  const checkFocus=async index=>{
    const form=page.locator("#gate form.keypad");
    assert.equal(await form.evaluate(el=>getComputedStyle(el).outlineStyle),"none");
    const current=page.locator(".pinDots span.current");
    assert.equal(await current.count(),1);
    assert.equal(await current.evaluate(el=>[...el.parentNode.children].indexOf(el)),index);
    assert.ok(await current.evaluate(el=>el.offsetWidth>=28&&el.offsetHeight>=32));
  };
  await page.keyboard.press("Tab");
  assert.ok(await page.locator(".keypad button:focus-visible").evaluate(el=>getComputedStyle(el).outlineStyle!=="none"));
  await page.locator("form.keypad").focus();
  await checkFocus(0);
  assert.equal(await page.locator(".pinDots span").count(),6);
  assert.equal(await page.locator("#gate input:visible").count(),0);
  const layout=await page.locator("#gate").evaluate(g=>({
    overflow:g.scrollHeight>g.clientHeight||g.scrollWidth>g.clientWidth,
    size:Math.min(...[...g.querySelectorAll("fieldset button")].map(b=>b.offsetHeight))
  }));
  assert.equal(layout.overflow,false,JSON.stringify({width,height}));
  assert.ok(layout.size>=44);
  for(const n of "00567")await digit(n);
  assert.equal(await dots.count(),5);
  await checkFocus(5);
  await page.getByRole("button",{name:"Удалить последнюю цифру"}).tap();
  assert.equal(await dots.count(),4);
  await checkFocus(4);
  await digit("7");
  assert.equal(count("unlock"),0);
  await digit("9");
  await page.getByText("Неверный PIN. Попробуй ещё раз.").waitFor();
  assert.equal(await dots.count(),0);
  await checkFocus(0);
  fail.set("unlock",0);
  for(const n of "005678")await digit(n);
  await page.getByText("Нет связи. Проверь подключение и повтори.").waitFor();
  assert.equal(await dots.count(),0);
  const release=delay("unlock");
  for(const n of "005678")await digit(n);
  await waitFor("unlock",3);
  await page.keyboard.press("Enter");
  await page.keyboard.press("8");
  release();
  await page.locator("#workspace").waitFor();
  assert.equal(count("unlock"),3);
  await close();
}

async function recovery(browser){
  const {page,delay,fail,count,waitFor,close}=await fixture(browser,1280,800,false);
  await page.locator("input[name=pin]").fill("005678");
  await page.locator("#workspace").waitFor();
  fail.set("visible",0);
  await page.evaluate(()=>{window.advance(301000);window.heartbeat()});
  await page.getByText("Проверяем доступ. Ждём подключения…").waitFor();
  await page.evaluate(()=>window.heartbeat());
  await page.locator("#workspace").waitFor();
  fail.set("sleep",0);
  await page.evaluate(()=>{window.advance(15000);window.background(true)});
  await waitFor("sleep",1);
  await page.evaluate(()=>{window.advance(299000);window.background(false)});
  await page.locator("#workspace").waitFor();
  const receipt=delay("decision"),timing=delay("time");
  await page.evaluate(()=>{
    window.confirmed=[];
    for(const label of ["seen","like"]){
      writeFeed("/api/decision",{source:"42",mid:1,label}).then(()=>window.confirmed.push(label));
    }
    activeSeconds=7;
  });
  await waitFor("decision",2);
  await page.locator("#appearance").click();
  const stale=delay("devices");
  await page.getByText("Устройства и выход",{exact:true}).click();
  await waitFor("devices",1);
  await page.evaluate(()=>window.background(true));
  await waitFor("time",1);
  fail.set("devices",401);
  stale();receipt();timing();
  await page.waitForFunction(()=>window.confirmed.length===2);
  await page.evaluate(()=>window.background(false));
  await page.getByText("Выйти на этом устройстве").waitFor();
  assert.equal(count("devices"),2);
  const revoke=delay("revoke");
  await page.getByText("Завершить",{exact:true}).click();
  await waitFor("revoke",1);
  await page.evaluate(()=>window.background(true));
  fail.set("revoke",401);
  revoke();
  await page.evaluate(()=>window.background(false));
  await waitFor("devices",3);
  await page.getByText("Выйти на этом устройстве").waitFor();
  assert.equal(count("revoke"),1);
  assert.equal(count("decision"),2);
  assert.equal(count("time"),1);
  assert.equal(count("unlock"),1);
  assert.equal(count("lock"),0);
  await close();
}

async function resumeBoundary(browser){
  const {page,fail,count,waitFor,close}=await fixture(browser,1280,800,false);
  const input=page.locator("input[name=pin]");
  const resume=async failures=>{
    const expected=count("sleep")+1;
    await page.evaluate(()=>window.background(true));
    await waitFor("sleep",expected);
    fail.set("resume",failures);
    await page.evaluate(()=>{window.advance(299000);window.background(false)});
  };
  await input.fill("005678");
  await page.locator("#workspace").waitFor();
  await resume(0);
  await waitFor("resume",2);
  await page.locator("#workspace").waitFor();
  await resume([0,0]);
  await waitFor("resume",4);
  await page.getByText("Проверяем доступ. Ждём подключения…").waitFor();
  assert.equal(await page.locator("#workspace").isVisible(),false);
  fail.set("resume",401);
  await page.evaluate(()=>{window.advance(5000);window.heartbeat()});
  await input.waitFor();
  assert.equal(count("resume"),5);
  assert.equal(count("lock"),1);
  assert.equal(count("unlock"),1);
  await close();
}

async function stalledResume(browser){
  const {page,count,waitFor,close}=await fixture(browser,1280,800,false);
  const phases=[];
  page.on("request",req=>{
    if(req.url().endsWith("/access/resume"))phases.push(req.postDataJSON().phase);
  });
  let rejectFirst;
  const stalled=new Promise(resolve=>rejectFirst=resolve);
  await page.route("**/access/resume",async route=>{
    await stalled;
    await route.fulfill({status:401,json:{}});
  },{times:1});
  await page.locator("input[name=pin]").fill("005678");
  await page.locator("#workspace").waitFor();
  await page.evaluate(()=>window.background(true));
  await waitFor("sleep",1);
  await page.evaluate(()=>{window.advance(299000);window.background(false)});
  await waitFor("resume",1);
  await page.locator("#workspace").waitFor();
  const late=page.waitForResponse(res=>res.url().endsWith("/access/resume")&&res.status()===401);
  rejectFirst();
  await late;
  await page.waitForTimeout(300);
  assert.deepEqual(phases,[2,2]);
  assert.equal(count("lock"),0);
  assert.equal(count("unlock"),1);
  assert.equal(await page.locator("#workspace").isVisible(),true);
  await close();
}

async function windowAccess(browser){
  const {page,delay,fail,count,waitFor,close}=await fixture(browser,1280,800,false);
  const input=page.locator("input[name=pin]");
  await input.fill("0056789");
  assert.equal(count("unlock"),0);
  await input.fill("00567");
  assert.equal(count("unlock"),0);
  const release=delay("unlock");
  await input.press("8");
  await input.press("Enter");
  await waitFor("unlock",1);
  release();
  await page.locator("#workspace").waitFor();
  const hidden=()=>page.evaluate(()=>document.documentElement.classList.contains("locked"));
  fail.set("visible",0);
  await page.evaluate(()=>window.heartbeat());
  await waitFor("visible",2);
  assert.equal(await hidden(),false);
  const late=delay("visible");
  await page.evaluate(()=>window.heartbeat());
  await waitFor("visible",3);
  await page.evaluate(()=>window.background(true));
  assert.equal(await hidden(),true);
  await waitFor("sleep",1);
  fail.set("resume",0);
  await page.evaluate(()=>{window.advance(290000);window.background(false)});
  await page.getByText("Проверяем доступ. Ждём подключения…").waitFor();
  late();
  assert.equal(await hidden(),true);
  await page.evaluate(()=>window.heartbeat());
  await page.locator("#workspace").waitFor();
  assert.equal(count("unlock"),1);
  const stale=delay("resume");
  await page.evaluate(()=>{window.background(true);window.background(false)});
  await waitFor("resume",3);
  await page.evaluate(()=>window.background(true));
  stale();
  assert.equal(await hidden(),true);
  await page.evaluate(()=>{window.advance(300000);window.background(false)});
  await input.waitFor();
  assert.equal(count("lock"),1);
  await input.fill("005678");
  await page.locator("#workspace").waitFor();
  fail.set("resume",401);
  await page.evaluate(()=>{window.background(true);window.background(false)});
  await input.waitFor();
  assert.equal(count("unlock"),2);
  assert.equal(count("lock"),2);
  const latePin=delay("unlock");
  await input.fill("005678");
  await waitFor("unlock",3);
  await page.evaluate(()=>{window.background(true);window.background(false)});
  latePin();
  await waitFor("lock",3);
  await input.waitFor();
  await input.fill("005678");
  await page.locator("#appearance").click();
  await page.getByText("Заблокировать",{exact:true}).click();
  await waitFor("lock",4);
  await input.waitFor();
  await input.fill("005678");
  await page.locator("#appearance").click();
  await page.getByText("Устройства и выход",{exact:true}).click();
  fail.set("logout",0);
  await page.getByText("Выйти на этом устройстве").click();
  await page.getByText("Повторить выход").click();
  await input.waitFor();
  assert.equal(count("logout"),2);
  await close();
}

(async()=>{
  const browser=await chromium.launch({channel:"chrome"});
  try{
    for(const [w,h] of [[1280,766],[320,568],[390,844],[844,390],[820,1180],[1180,820]])await keypad(browser,w,h);
    await windowAccess(browser);
    await resumeBoundary(browser);
    await stalledResume(browser);
    await recovery(browser);
  }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
