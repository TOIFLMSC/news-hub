// Synthetic channel history and feed. No request leaves the browser fixture.
const {chromium}=require("playwright");
const assert=require("node:assert/strict");

async function check(browser,width){
  const mobile=width<600;
  const page=await browser.newPage({viewport:{width,height:844},isMobile:mobile,hasTouch:mobile});
  page.setDefaultTimeout(6000);
  const errors=[],votes=[],exports=[];
  page.on("pageerror",error=>errors.push(error.message));
  const post={source:"11",mid:"2",name:"Канал",published:1700000000,kind:"messagePhoto",
    body:"Публикация",media:{mime:"image/jpeg",width:360,height:200},category:"tech",
    rateable:true,exportable:false,saveable:false,story:"same",interactive:true,
    keyboard:{revision:"test",rows:[[{kind:"copy",text:"Копировать",copy:"Публикация"}]]}};
  const other={...post,source:"12",kind:"messageText",media:null,exportable:true,
    interactive:false,keyboard:null};
  await page.route("**/*",route=>{
    const request=route.request(),url=new URL(request.url()),path=url.pathname;
    if(url.origin!=="http://127.0.0.1:18902")return route.abort();
    if(["/","/reader.js","/reader.css","/access.js","/access.css","/favicon.svg","/icon-180.png"].includes(path))
      return route.fulfill({path:"news_hub/web"+(path==="/"?"/index.html":path)});
    if(/^\/(media\/download|api\/(forward|story))\//.test(path))exports.push(path);
    if(path.startsWith("/media/"))return route.fulfill({path:"news_hub/web/favicon.svg"});
    if(path==="/api/decision")votes.push(request.postDataJSON());
    const json={
      "/session":{session:"mock"},
      "/api/auth":{state:"ready",connection:"Ready",sources:1},
      "/api/chats":{folders:{},counts:{},total:1,chats:[
        {id:"11",name:"Канал",channel:true,protected:true,analyzable:true,active:false}
      ]},
      "/api/open/11":{messages:[post],boundary:"0"},
      "/api/history/11":{messages:[]},
      "/api/timeline":{items:[post,other],threshold:.5,sources:2,queued:0,topicCounts:{tech:2}}
    }[path]||{sources:1};
    return route.fulfill({json});
  });
  const card=page.locator('#posts article[data-source="11"]');
  const like=card.locator(".votes button").first();
  async function checkControls(){
    await like.waitFor();
    assert.equal(await card.locator(".forward,.botRow button").count(),0);
    await card.locator("img[src*='/media/11/2']").click();
    await page.locator("#viewer[open]").waitFor();
    assert.equal(await page.locator("#saveMedia").isVisible(),false);
    assert.equal(await page.locator("#saveMedia").getAttribute("href"),null);
    assert.equal(await page.locator("#shareMedia").isVisible(),false);
    await page.locator("#exitMedia").click();
    await like.click();
  }
  await page.goto("http://127.0.0.1:18902/#ticket=test");
  await page.locator('[data-cid="11"]').click();
  await checkControls();
  await page.locator("#news").click();
  await page.locator(".story").waitFor();
  assert.equal(await page.locator(".storyActions").count(),0);
  assert.equal(await page.locator('article[data-source="12"] .forward').count(),1);
  await checkControls();
  assert.equal(votes.filter(v=>v.label==="like").length,2);
  assert.deepEqual(exports,[]);
  assert.deepEqual(errors,[]);
  await page.close();
  console.log("Protected channel and feed OK",width);
}

(async()=>{
  const browser=await chromium.launch({channel:"chrome"});
  try{
    for(const width of [1180,390])await check(browser,width);
  }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
