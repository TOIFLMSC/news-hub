// Local Chrome only. All API calls, including read receipts, stay inside the fixture.
const {chromium}=require("playwright");
const assert=require("node:assert/strict");
const labels=["politics","economy","ai","tech","science","games","society","other"];
const sample=[
 ["politics","Мировая повестка","Делегации договорились о встрече в пятницу. На повестке — новый порядок пересечения границы и открытие двух пунктов пропуска."],
 ["economy","Деловая среда","Биржа продлевает вечернюю сессию на час. Новый график вступит в силу в понедельник и затронет торги акциями и облигациями."],
 ["ai","Мастерская ИИ","Вышла открытая модель распознавания речи. Она работает без подключения к сети и различает нескольких собеседников."],
 ["tech","Инженерный журнал","Обновление браузера уменьшило расход памяти при работе с десятками открытых вкладок."],
 ["tech","Разработка","Новый движок выгружает неактивные страницы. Разработчики рассказали, как восстанавливается их состояние."],
];
async function test(browser,width){
  const mobile=width<940;
  const page=await browser.newPage({viewport:{width,height:850},hasTouch:mobile});
  page.setDefaultTimeout(4000);
  const errors=[],changes=[];
  page.on("pageerror",e=>errors.push(e.message));
  await page.route("**/*", async route=>{
    const req=route.request(),url=new URL(req.url()),p=url.pathname;
    if(["/","/reader.js","/reader.css","/favicon.svg"].includes(p))
      return route.fulfill({path:"news_hub/web"+(p==="/"?"/index.html":p)});
    let json={sources:5};
    if(p==="/session")json={session:"mock"};
    if(p==="/api/auth")json={state:"ready",connection:"Ready",sources:5};
    if(p==="/api/chats")json={total:5,readRevision:1,counts:{},folders:{},chats:sample.map(([_,name],i)=>({id:String(i+1),name,channel:true,active:true,preview:""}))};
    if(p==="/api/unread"){await new Promise(r=>setTimeout(r,100));json={readRevision:1,changed:{}}}
    if(p==="/api/pilot/topic")changes.push(req.postDataJSON());
    if(p==="/api/timeline"){
      const order=url.searchParams.get("order").split(",");
      const filter=url.searchParams.get("category");
      const items=sample.map(([category,name,body],i)=>({
        category,name,body,source:String(i+1),mid:"21",revision:3,predicted:category,
        published:Math.floor(Date.now()/1000)-6000+i*360,score:.73,story:category,kind:"messageText"
      })).filter(m=>filter==="all"||m.category===filter).sort((a,b)=>order.indexOf(a.category)-order.indexOf(b.category));
      json={items,topicCounts:{politics:1,economy:1,ai:1,tech:2},threshold:.5,sources:5,queued:0};
    }
    return route.fulfill({json}).catch(()=>{});
  });
  const theme=({1024:"mist",761:"night",390:"day"})[width]||"glass";
  await page.addInitScript(t=>localStorage.setItem("hub.theme",JSON.stringify(t)),theme);
  await page.goto("http://127.0.0.1:18902/#ticket=test");
  const click=selector=>page.locator(selector).first().click();
  await click("#news");
  const first=()=>page.locator(".topicSection").first().getAttribute("data-section");
  assert.equal(await first(),"politics");
  await page.waitForTimeout(260);
  if(process.env.TOPIC_SHOTS)await page.screenshot({path:".local/topics"+width+".png"});
  assert(await page.evaluate(()=>document.body.scrollWidth<=innerWidth));
  if(mobile){
    await page.tap("#orderTopics");
    if(process.env.TOPIC_SHOTS)await page.screenshot({path:".local/order"+width+".png"});
    if(width===761||width===390){
      const cdp=await page.context().newCDPSession(page);
      const rect=await page.locator(".prioritySheet .grip").first().boundingBox();
      for(const dy of [0,10,20,40,64,70,71]){
        await cdp.send("Input.dispatchTouchEvent",{type:dy===0?"touchStart":"touchMove",
          touchPoints:[{x:rect.x+16,y:rect.y+14+dy}]});
        await page.waitForTimeout(40);
      }
      await cdp.send("Input.dispatchTouchEvent",{type:"touchEnd",touchPoints:[]});
    }else await page.tap(".prioritySheet .lower");
    await page.tap(".prioritySheet+.primary");
  }else{
    const row=page.locator("#priorityList .priorityEditor .topicRow");
    assert.equal(await row.count(),labels.length);
    const a=await row.nth(1).boundingBox(),b=await row.nth(0).boundingBox();
    await page.mouse.move(a.x+82,a.y+20);await page.mouse.down();
    await page.mouse.move(b.x+85,b.y+3,{steps:12});await page.mouse.up();
  }
  await page.waitForSelector('.topicSection:first-child[data-section=economy]');
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.getItem("hub.topicOrder"))[0]),"economy");
  await click(".editTopic");
  if(process.env.TOPIC_SHOTS)await page.screenshot({path:".local/change"+width+".png"});
  await click(".topicChooser [data-section=science]");
  await page.waitForSelector('.topicSection[data-section=science]');
  assert.deepEqual(changes[0].items,[{source:"2",mid:"21",revision:3,category:"science"}]);
  await click("#toast button");await page.waitForSelector('.topicSection[data-section=economy]');
  assert.equal(changes[1].items[0].category,null);
  await click(".story .editTopic");await click(".topicChooser [data-section=ai]");
  await page.waitForSelector('[data-section=ai] .story');
  assert.deepEqual(changes[2].items.map(r=>r.source),["4","5"]);
  assert.equal(await page.locator(".topicSection[data-section=tech]").count(),0);
  if(!mobile){
    await page.locator('#priorityList [data-section=politics] button').press("Alt+ArrowUp");
    await page.waitForSelector('.topicSection:first-child[data-section=politics]');
  }
  await page.selectOption("#category","tech");
  await page.waitForSelector(".topicSection[data-section=tech] .story");
  await click(".story .editTopic");await click(".topicChooser [data-section=games]");
  await page.waitForSelector(".topicSection[hidden]",{state:"attached"});
  assert.equal(await page.locator(".topicSection:visible").count(),0);
  await click("#toast button");
  await page.waitForSelector(".topicSection[data-section=tech] .story");
  await click('[data-mode=review]');await page.waitForSelector(".feedHint");
  assert.equal(await page.locator(".editTopic,.topicHeading").count(),0);
  assert.deepEqual(errors,[]);
  await page.close();
  console.log(width,"OK");
}
(async()=>{
  const browser=await chromium.launch({channel:"chrome"});
  try{for(const width of [1280,375,320,761,390,1024])await test(browser,width)}
  finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
