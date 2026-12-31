// Synthetic responses only. Run from the repo root with Playwright and Chrome.
const {chromium}=require("playwright");
const assert=require("node:assert/strict");

const started=1760000000;
const issue={name:"Новости науки",kind:"transient",reason:"getChatHistory",code:403,
  started,ended:null,duration:120,retries:1,affected:8,outcome:null};
const longName="<img src=x onerror=alert(1)>"+"а".repeat(130);
const incidents=[
  issue,
  {...issue,name:longName,reason:"getChat",code:400,lastReason:"getChatHistory",lastCode:403},
  {...issue,name:null,kind:"denied",reason:"chatMemberStatusBanned",code:null,affected:0},
  {...issue,ended:started+120,outcome:"recovered"},
  {kind:"left",outcome:"left",reason:"leaveChat",retries:0,affected:0},
  {kind:"excluded",outcome:"excluded",reason:"exclude"},
  {kind:"denied",outcome:"revoked",reason:"updateChatHasProtectedContent"},
  {kind:"transient",outcome:"recovered",reason:"incompleteHistory",lastReason:"updateNewChat"}
];

async function test(browser,width,height){
  const mobile=width===320;
  const page=await browser.newPage({viewport:{width,height},isMobile:mobile,hasTouch:mobile});
  page.setDefaultTimeout(4000);
  const errors=[],requests=[];
  page.on("pageerror",e=>errors.push(e.message));
  const report={samples:123,threshold:.5,sources:7,ratings:{},counts:{},days:[],time:[]};
  let status={samples:123,rankPaused:true,sourceHealth:{transient:2,denied:1,affected:16,incidents}};
  await page.route("**/*",route=>{
    const request=route.request(),{origin,pathname:path}=new URL(request.url());
    if(origin!=="https://fixture.invalid")return route.abort();
    if(["/","/reader.js","/reader.css","/access.js","/access.css","/favicon.svg","/icon-180.png"].includes(path))
      return route.fulfill({path:"news_hub/web"+(path==="/"?"/index.html":path)});
    const responses={
      "/session":{session:"mock"},
      "/api/auth":{state:"ready",connection:"Ready",sources:7},
      "/api/chats":{folders:{},chats:[],total:0},
      "/api/timeline":{sources:7,items:[],threshold:.5,topicCounts:{}},
      "/api/pilot":{...report,...status},
      "/api/settings/source-health":status
    };
    if(path==="/api/pilot"||path.startsWith("/api/settings/"))requests.push([request.method(),path]);
    return route.fulfill({json:responses[path]||{}});
  });
  await page.goto("https://fixture.invalid/#ticket=test");
  const click=selector=>page.locator(selector).click();
  const box=page.locator(".pilotBody"),history=box.locator(".sourceHealth");
  const rows=history.locator(".sourceIncident");
  const checkWidth=async()=>assert(await box.evaluate(el=>el.scrollWidth<=el.clientWidth));
  async function checkHistory(){
    await history.waitFor();
    const note=await box.locator("[role=status]").innerText();
    assert.match(note,/оценки новых постов на паузе до завершения проверок/);
    assert.equal(note.includes("подборка сохранена"),status.samples>0);
    assert.equal(await rows.first().isVisible(),false);
    await history.locator("summary").click();
    assert.equal(await rows.count(),incidents.length);
    const text=await history.innerText();
    assert.match(text,/Временно недоступны\s*2.*Доступ закрыт\s*1.*Затронуто оценок\s*16/s);
    if(status.sourceHealth.adjustments)assert.match(text,/Правок без оценки\s*3/);
    else assert.doesNotMatch(text,/Правок без оценки/);
    const messages=await rows.allTextContents();
    assert.match(messages[0],/Новости науки.*Временно недоступен.*историю канала.*getChatHistory.*Код 403/);
    assert.match(messages[0],/Начало.*Длительность2 мин 0 сПовторов1Затронуто оценок8/);
    assert.match(messages[1],/getChat.*Код 400.*getChatHistory.*Код 403/);
    assert.equal(await rows.nth(1).locator("b").first().innerText(),longName);
    assert.equal(await history.locator("img,script").count(),0);
    assert.match(messages[2],/Канал без названия.*Доступ закрыт.*заблокирован/);
    assert.doesNotMatch(messages[2],/Код null|undefined/);
    assert.match(messages[3],/Доступ восстановлен/);
    assert.match(messages[4],/Выход из канала.*Повторов0Затронуто оценок0/);
    assert.match(messages[5],/Исключён из ленты/);
    assert.match(messages[6],/Доступ отозван/);
    assert.match(messages[7],/Telegram вернул неполную историю канала.*Изменились сведения о канале.*updateNewChat/);
    assert.doesNotMatch(await history.innerText(),/undefined|NaN|Invalid Date/);
    await checkWidth();
  }
  await click("#appearance");
  await click("#openSourceHealth");
  assert.equal(await page.locator("#dialogTitle").innerText(),"Доступность каналов");
  await checkHistory();
  assert.match(await box.innerText(),/Примеров в модели · 123/);
  for(const selector of ["#dialogTitle",".sourceHealthBody .budgetLine b"]){
    assert(await page.locator(selector).evaluate(el=>el.scrollWidth<=el.clientWidth&&
      el.clientHeight<=Math.ceil(parseFloat(getComputedStyle(el).lineHeight))),selector);
  }
  if(process.env.SOURCE_HEALTH_SHOTS)await page.screenshot({path:".local/source-health-"+width+".png"});
  status={samples:123,rankPaused:false,sourceHealth:{incidents:[]}};
  await box.getByRole("button",{name:"Обновить",exact:true}).click();
  await box.getByText("Сбои доступа пока не зарегистрированы.").waitFor();
  assert.equal(await history.count(),0);
  assert.equal(await box.locator("[role=status]").count(),0);
  await click("#goBack");
  assert.equal(await page.locator("#dialogTitle").innerText(),"Настройки");
  await click("#close");
  await click("#news");
  status={samples:0,rankPaused:true,sourceHealth:{transient:2,denied:1,affected:16,adjustments:3,incidents}};
  await click("#pilotReport");
  await checkHistory();
  await click("#close");
  status={};
  await click("#pilotReport");
  await box.getByText("Модель и нагрузка").waitFor();
  assert.equal(await history.count(),0);
  assert.equal(await box.locator("[role=status]").count(),0);
  await checkWidth();
  assert.deepEqual(requests,[
    ["GET","/api/settings/source-health"],["GET","/api/settings/source-health"],
    ["GET","/api/pilot"],["GET","/api/pilot"]
  ]);
  await page.close();
  assert.deepEqual(errors,[]);
  console.log("Source health OK",width);
}

(async()=>{
  const browser=await chromium.launch({channel:"chrome"});
  try{
    for(const [width,height] of [[320,568],[768,1024],[1280,800]])await test(browser,width,height);
  }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
