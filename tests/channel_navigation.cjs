// All requests stay in this synthetic fixture. Run from the repo root with Playwright and Chrome.
const {chromium}=require("playwright"),assert=require("node:assert/strict");
const sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms));
async function check(browser,width){
  const touch=width<1000;
  const page=await browser.newPage({viewport:{width,height:800},hasTouch:touch,isMobile:touch});
  page.setDefaultTimeout(4500);
  const errors=[],reads=[],views=[],tails=[];
  page.on("pageerror",e=>errors.push(e.message));
  const channels=Array.from({length:60},(_,i)=>({
    id:String(10+i),name:"Канал "+i,channel:true,lastMid:"500",unread:480
  }));
  channels[3]={id:"13",name:"Пустой канал",channel:true,lastMid:"0",unread:0};
  channels[59]={id:"69",name:"Супергруппа",forum:true};
  let revision=1,holdRead,holdPage;
  const messages=(source,first,last)=>Array.from({length:last-first+1},(_,i)=>({
    source,mid:String(first+i),kind:"messageText",body:"Публикация ".repeat(30),published:1700000000+i
  }));
  await page.route("**/*",async route=>{
    const url=new URL(route.request().url()),path=url.pathname,id=path.split("/")[3],q=url.searchParams;
    const send=opts=>route.fulfill(opts).catch(()=>{});
    if(["/","/reader.js","/reader.css","/favicon.svg","/access.js","/access.css","/icon-180.png"].includes(path))
      return send({path:"news_hub/web"+(path==="/"?"/index.html":path)});
    let json={};
    if(path==="/session")json={session:"mock"};
    if(path==="/api/auth")json={state:"ready",sources:0,connection:"Ready"};
    if(path==="/api/chats")json={chats:channels,folders:{},counts:{},total:0,readRevision:revision};
    if(path==="/api/unread"){
      await sleep(60);
      json=Number(q.get("after"))===revision?{readRevision:revision,changed:{}}:
        {readRevision:revision,changed:{"10":1},counts:{},latest:{"10":{lastMid:channels[0].lastMid}}};
    }
    if(path==="/api/topics/69")json={topics:Array.from({length:45},(_,i)=>({id:i+1,name:"Тема "+(i+1)}))};
    if(path.startsWith("/api/open/")&&id!=="0"){
      await sleep(110);
      json=id==="13"?{boundary:"0",messages:[],unread:0}:
        {boundary:"20",messages:messages(id,1,40),unread:480};
    }
    if(path.startsWith("/api/history/")){
      const anchor=Number(q.get("anchor"));
      json={messages:[]};
      if(q.get("tail")==="true"){
        tails.push([id,anchor]);
        if(holdPage)await holdPage;
        json={messages:messages(id,anchor-39,anchor)};
      }else if(q.get("direction")==="after"&&anchor===500)json={messages:messages(id,501,501)};
    }
    if(path.startsWith("/api/read-all/")){
      reads.push([id,q.get("through")]);
      if(holdRead)await holdRead;
      json={ok:true,boundary:q.get("through")||"500"};
    }
    if(path.startsWith("/api/visible/"))views.push([id,Number(path.split("/")[4])]);
    if(path.startsWith("/api/sponsors/"))json={ads:[]};
    return send({json});
  });
  const row=id=>page.locator('[data-cid="'+id+'"]');
  const arrow=page.locator("#jumpEnd"),sc=page.locator("#scroll"),list=page.locator("#chats");
  const current=()=>page.locator("#posts article[data-mid]").last().getAttribute("data-mid");
  const scrollTo=y=>sc.evaluate((node,top)=>node.scrollTop=top,y);
  const bottom=()=>sc.evaluate(node=>node.scrollHeight-node.clientHeight-node.scrollTop);
  await page.goto("http://127.0.0.1:18902/#ticket=test");
  await row(13).dblclick();
  await sleep(340);
  assert.deepEqual(reads,[],"an empty channel has no bounded post to mark as read");
  await row(10).click();
  await page.waitForSelector("#posts .forward");
  await page.locator("#posts .forward").first().click();
  const search=page.locator("#picker input[type=search]");
  const focused=()=>search.evaluate(node=>document.activeElement===node);
  assert.equal(await focused(),!touch);
  if(touch)await search.tap();
  assert(await focused());
  await page.keyboard.type("Супергруппа");
  await page.locator('[data-recipient="69"]').click();
  assert.equal(await focused(),!touch);
  await page.locator("#goBack").click();
  assert.equal(await focused(),!touch);
  await page.locator("#close").click();
  await arrow.waitFor();
  const bounds=await arrow.boundingBox();
  assert(bounds.width>=44&&bounds.width===bounds.height);
  let release;
  holdRead=new Promise(resolve=>release=resolve);
  await arrow.click();
  await page.waitForSelector('#posts [data-mid="500"]');
  assert.equal(await current(),"500");
  assert(await bottom()<=2);
  assert.deepEqual(reads,[["10","500"]]);
  channels[0].lastMid="501";revision++;
  await arrow.waitFor();
  release();holdRead=null;
  await page.waitForSelector('#posts [data-mid="501"]',{state:"attached"});
  await sleep(200);
  assert(!views.some(([id,mid])=>id==="10"&&mid>500));
  await arrow.press("Enter");
  await arrow.waitFor({state:"hidden"});
  assert(await bottom()<=2);
  assert.deepEqual(reads.at(-1),["10","501"]);
  if(!touch||width>760){
    await scrollTo(0);
    await arrow.waitFor();
    await row(10).dblclick();
    await arrow.waitFor({state:"hidden"});
    assert(await bottom()<=2);
    assert.deepEqual(reads.at(-1),["10","501"]);
    holdPage=new Promise(resolve=>release=resolve);
    await row(11).dblclick();
    await page.waitForFunction(()=>document.querySelector("#title").textContent==="Канал 1");
    await page.waitForSelector('#posts [data-mid="40"]');
    await page.waitForFunction(()=>loading&&jumping);
    await sleep(150);
    assert.deepEqual(tails.at(-1),["11",500]);
    // A periodic refresh or a bot callback can request the edge while the tail is pending.
    await page.evaluate(()=>page("after").catch(()=>{}));
    assert(await page.evaluate(()=>loading&&jumping));
    await row(12).click();
    await page.waitForSelector('#posts [data-source="12"]');
    const position=await sc.evaluate(node=>node.scrollTop);
    release();holdPage=null;
    await sleep(220);
    assert.equal(await current(),"40");
    assert.equal(await sc.evaluate(node=>node.scrollTop),position);
    assert(!reads.some(([id])=>id==="11"));
  }
  if(touch){
    if(width<=760)await page.locator("#back").click();
    await list.evaluate(node=>node.scrollTop=node.scrollHeight);
    const before=await list.evaluate(node=>node.scrollTop);
    await row(69).tap();
    const threads=page.locator("#threads");
    await threads.locator(".choice").first().waitFor();
    await sleep(250);
    const cdp=await page.context().newCDPSession(page);
    const box=await threads.boundingBox();
    const swipe=async(dx,dy)=>{
      for(let i=0;i<=8;i++){
        await cdp.send("Input.dispatchTouchEvent",{type:i?"touchMove":"touchStart",
          touchPoints:[{x:box.x+30+dx*i/8,y:box.y+320+dy*i/8}]});
        await sleep(25);
      }
      await cdp.send("Input.dispatchTouchEvent",{type:"touchEnd",touchPoints:[]});
    };
    await swipe(15,-250);
    await sleep(250);
    assert(await threads.evaluate(n=>n.scrollTop>0));
    await swipe(110,6);
    await threads.waitFor({state:"hidden"});
    assert.equal(await list.evaluate(node=>node.scrollTop),before);
  }
  assert.deepEqual(errors,[]);
  console.log({width,reads,tails});
  await page.close();
}
(async()=>{
  const browser=await chromium.launch({channel:"chrome"});
  try{for(const width of [390,820,1280])await check(browser,width)}
  finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
