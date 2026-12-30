// Synthetic local browser fixture. No Telegram or authenticated browser profile.
const {chromium}=require("playwright");
const assert=require("node:assert/strict");
const pageUrl="http://127.0.0.1:18909";

async function check(browser,width){
  const page=await browser.newPage({viewport:{width,height:800},hasTouch:width<900,isMobile:width<900});
  page.setDefaultTimeout(5000);
  const calls=[],errors=[];
  page.on("pageerror",err=>errors.push(err.message));
  const post=mid=>({source:"-20",mid:String(mid),kind:"messageText",published:1700000000+mid,
    body:"Текст публикации ".repeat(22)});
  const forwarded={name:"Канал А",chat:"-10",mid:"1",ref:"forward"};
  const longName="Канал "+("ДлинноеНазвание".repeat(14))+" · Конец";
  const messages=Array.from({length:18},(_,n)=>post(n+1));
  messages[8].forwarded=forwarded;
  messages[8].menuStamp="a".repeat(64);
  let joined=false;
  let fail=false;
  await page.route("**/*",async route=>{
    const req=route.request(),url=new URL(req.url()),path=url.pathname;
    if(url.origin!==pageUrl)return route.abort();
    const send=options=>route.fulfill(options).catch(()=>{});
    if(["/","/reader.js","/reader.css","/favicon.svg","/access.js","/access.css","/icon-180.png"].includes(path))
      return send({path:"news_hub/web"+(path==="/"?"/index.html":path)});
    if(path.startsWith("/media/"))return send({path:"news_hub/web/favicon.svg"});
    let json={};
    if(path==="/session")json={session:"mock"};
    if(path==="/api/auth")json={state:"ready",connection:"Ready",sources:joined?2:1};
    if(path==="/api/chats")json={chats:[{id:"-20",name:"Канал Б",channel:true,active:true}],
      folders:{},counts:{},total:1,readRevision:1};
    if(path==="/api/unread"){
      await new Promise(resolve=>setTimeout(resolve,100));
      json={changed:{},readRevision:1};
    }
    if(path==="/api/open/-20")json={messages,boundary:"0",unread:0};
    if(path.startsWith("/api/history/"))json={messages:[]};
    if(path==="/api/timeline")json={items:messages.map(m=>({...m,name:"Канал Б",category:"tech",score:.8})),
      threshold:.5,sources:1,topicCounts:{tech:18}};
    if(path==="/api/decision"){
      calls.push(req.postDataJSON().label);
      if(fail&&req.postDataJSON().label==="like"){
        fail=false;
        return send({status:503,json:{}});
      }
      json={sources:1};
    }
    if(path==="/api/origin/open"){
      assert.deepEqual(req.postDataJSON(),{ref:"forward"});
      const photo=mid=>({...post(mid),source:"-10",kind:"messagePhoto",body:mid===1?"Точный оригинал":"",
        media:{mime:"image/jpeg",width:320,height:180}});
      json={name:"Канал А",source:"-10",media:"grant",message:{...photo(2),parts:[photo(1),photo(2)]}};
    }
    if(path==="/api/origin/preview"){
      calls.push("preview");
      assert.deepEqual(req.postDataJSON(),{ref:"forward"});
      json={ticket:"approval",action:"link",subscribed:false,name:longName};
    }
    if(path==="/api/subscription/preview"){
      calls.push("subscription");
      json={ticket:"leave",action:"leave",private:true,name:longName};
    }
    if(path==="/api/subscription/confirm"){
      const {ref}=req.postDataJSON();
      calls.push(ref);
      joined=ref==="approval";
      json={state:joined?"linked":"left",sources:joined?2:1};
    }
    return send({json});
  });
  await page.goto(pageUrl+"/#ticket=test");
  await page.locator('[data-cid="-20"]').click();
  const card=page.locator('#posts article[data-mid="9"]');
  const sc=page.locator("#scroll"),position=()=>sc.evaluate(el=>el.scrollTop);
  await card.locator(".origin button").waitFor();
  await card.evaluate(el=>el.scrollIntoView({block:"center"}));
  const before=await position();
  await card.locator(".origin button").click();
  await page.getByText("Точный оригинал").waitFor();
  assert.equal(await page.locator("#picker img[src*='origin=grant']").count(),2);
  assert.equal(await page.locator("#dialogTitle").innerText(),"Канал А");
  await page.locator("#close").click();
  assert.equal(await position(),before);
  assert.deepEqual(calls,[]);
  const up=card.getByRole("button",{name:"Интересно",exact:true});
  async function checkName(){
    const title=page.getByText(longName,{exact:true});
    assert.ok(await title.evaluate(el=>{
      const style=getComputedStyle(el);
      return style.whiteSpace!=="nowrap"&&el.scrollWidth<=el.clientWidth&&
        el.scrollHeight<=el.clientHeight&&el.getBoundingClientRect().height>40&&
        getComputedStyle(el.parentNode).overflowY==="auto";
    }));
  }
  await up.click();
  await page.getByRole("button",{name:"Подписаться и добавить в разбор"}).waitFor();
  await checkName();
  await page.getByRole("button",{name:"Отмена"}).click();
  assert.equal(await up.getAttribute("aria-pressed"),"true");
  assert.deepEqual(calls,["like","preview"]);
  await up.click();
  await page.waitForFunction(()=>document.querySelector('#posts article[data-mid="9"] .votes button')
    .getAttribute("aria-pressed")==="false");
  await up.click();
  await page.getByRole("button",{name:"Подписаться и добавить в разбор"}).click();
  await page.locator("#picker").waitFor({state:"hidden"});
  assert.deepEqual(calls,["like","preview","remove","like","preview","approval"]);
  await page.locator(".subscription").click();
  await page.getByText(/новое приглашение/).waitFor();
  await checkName();
  await page.getByRole("button",{name:"Отмена"}).click();
  assert.deepEqual(calls.slice(-1),["subscription"]);
  await page.locator(".subscription").click();
  await page.getByRole("button",{name:"Отписаться"}).click();
  await page.locator("#picker").waitFor({state:"hidden"});
  assert.deepEqual(calls.slice(-2),["subscription","leave"]);
  await page.locator("#news").click();
  await card.locator(".origin button").waitFor();
  await card.evaluate(el=>el.scrollIntoView({block:"center"}));
  fail=true;
  await up.click();
  await page.getByRole("button",{name:"Подписаться и добавить в разбор"}).waitFor({timeout:8000});
  await page.getByRole("button",{name:"Отмена"}).click();
  assert.equal(await up.getAttribute("aria-pressed"),"true");
  assert.deepEqual(calls.filter(c=>c!=="seen").slice(-3),["like","like","preview"]);
  await up.click();
  await page.waitForFunction(()=>document.querySelector('#posts article[data-mid="9"] .votes button')
    .getAttribute("aria-pressed")==="false");
  fail=true;
  await up.click();
  await page.waitForFunction(()=>document.getElementById("toast").hidden===false);
  await card.locator(".origin button").click();
  await page.getByText("Точный оригинал").waitFor();
  await page.evaluate(()=>window.dispatchEvent(new Event("online")));
  await page.waitForFunction(()=>document.querySelector('#posts article[data-mid="9"] .votes button')
    .getAttribute("aria-pressed")==="true");
  assert.equal(await page.locator("#dialogTitle").innerText(),"Канал А");
  assert.equal(await page.getByText("Точный оригинал").count(),1);
  assert.deepEqual(calls.filter(c=>c!=="seen").slice(-3),["remove","like","like"]);
  assert.deepEqual(errors,[]);
  console.log("Origins OK",width);
  await page.close();
}
(async()=>{
  const browser=await chromium.launch({channel:"chrome"});
  try{for(const width of [390,820,1280])await check(browser,width)}
  finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
