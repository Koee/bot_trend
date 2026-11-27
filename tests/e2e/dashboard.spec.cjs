module.exports = async (page, url = "http://127.0.0.1:8766", output = "reports/private") => {
  const errors = [];
  let mutations = 0;
  const need = (condition, detail) => { if (!condition) throw new Error(detail); };
  page.on("console", msg => { if (msg.type() === "error") errors.push(msg.text()); });
  page.on("pageerror", error => errors.push(error.message));
  await page.route("**/*", async route => {
    const request = route.request();
    if (new URL(request.url()).origin !== url) {
      errors.push("Unexpected external request");
      return route.abort();
    }
    if (request.method() === "POST") mutations++;
    return route.continue();
  });
  await page.setViewportSize({width:1440,height:1000});
  const response=await page.goto(url);
  need(response.headers()["x-bot-trend-fixture"]==="isolated","Refusing to edit a non-test Watchlist");
  async function screenshot(name) {
    await page.screenshot({path:output+"/dashboard-"+name+".png",fullPage:name!=="mobile"});
  }
  async function go(label, heading) {
    await page.getByRole("link",{name:label,exact:true}).click();
    await page.getByRole("heading",{name:heading,exact:true}).waitFor();
  }
  await page.getByRole("heading",{name:"Theo nhóm ngành"}).waitFor();
  need(await page.locator("#contract").textContent()==="CONTRACT_BLOCKED","DNSE gate");
  await screenshot("market");
  await go("Quản lý Watchlist","Danh sách · sqlite");
  await page.getByLabel("Tìm mã").fill("FPT");
  await page.getByRole("cell",{name:"FPT",exact:true}).waitFor();
  need(await page.locator("tbody tr").count()===1,"Watchlist filter");
  await page.getByLabel("Tìm mã").fill("");
  await screenshot("watchlist");
  await page.evaluate(async () => {
    const entries = (await (await fetch("/api/watchlist")).json()).entries;
    if (entries.some(row=>row.symbol==="ZZZ")) {
      throw new Error("E2E requires a fresh isolated dashboard");
    }
  });
  await page.getByLabel("Mã mới").fill("ZZZ");
  await page.getByRole("button",{name:"Thêm mã"}).click();
  let row=page.getByRole("row").filter({has:page.getByRole("cell",{name:"ZZZ",exact:true})});
  await row.getByRole("button",{name:"Tắt",exact:true}).click();
  await row.getByRole("button",{name:"Bật",exact:true}).click();
  await row.getByRole("button",{name:"Tắt",exact:true}).waitFor();
  await row.getByRole("button",{name:"Đổi nhóm"}).click();
  await page.getByLabel("Mã nhóm ngành",{exact:true}).fill("test_group");
  await page.getByRole("button",{name:"Lưu nhóm ZZZ"}).click();
  await row.getByRole("cell",{name:"test_group",exact:true}).waitFor();
  await row.getByRole("button",{name:"Xóa"}).click();
  await page.getByRole("button",{name:"Xác nhận xóa ZZZ"}).click();
  await row.waitFor({state:"detached"});
  await go("Phân tích cổ phiếu","Nến và khối lượng · MOCK");
  const chart=page.getByRole("img",{name:"Biểu đồ nến và chỉ báo"});
  for(const ticker of ["HPG","FPT"]){
    await page.getByLabel("Mã cổ phiếu").selectOption(ticker);
    await page.getByText(ticker+" · HOSE · MOCK · MOCK",{exact:true}).waitFor();
  }
  for(const days of ["14","30","90","7"]){
    await page.getByLabel("Khoảng thời gian").selectOption(days);
    await chart.waitFor();
    need(await page.getByLabel("Khoảng thời gian").inputValue()===days,"Window selector "+days);
  }
  await page.getByLabel("EMA20",{exact:true}).uncheck();
  need(!await page.getByLabel("EMA20",{exact:true}).isChecked(),"EMA20 switch");
  await page.getByLabel("EMA20",{exact:true}).check();
  await chart.focus();await page.keyboard.press("ArrowRight");
  await page.getByText(/· O .*· H .*· L .*· C /).waitFor();
  await screenshot("stock");
  for(const ticker of ["VEA","ACV"]){
    await page.getByLabel("Mã cổ phiếu").selectOption(ticker);
    await page.getByText("VENUE_CALENDAR_NOT_VERIFIED",{exact:true}).waitFor();
    need(await chart.count()===0,"Unsupported venue rendered a chart");
  }
  await go("Trung tâm tín hiệu","Tín hiệu thử nghiệm · MOCK");
  await page.getByLabel("Trạng thái").selectOption("WATCH");
  await page.getByRole("cell",{name:"WATCH",exact:true}).first().waitFor();
  await screenshot("signals");
  await go("Backtesting","Mô phỏng Backtest");
  await page.getByRole("button",{name:"Chạy backtest MOCK"}).click();
  await page.getByRole("heading",{name:"Mã bị loại"}).waitFor();
  await page.getByRole("cell",{name:"ACV",exact:true}).waitFor();
  await screenshot("backtest");
  await go("Paper Trading","Lịch sử danh mục");
  await screenshot("paper");
  await go("Telegram Preview","Trạng thái cục bộ");
  await page.getByLabel("Mã cổ phiếu").selectOption("FPT");
  await page.getByRole("button",{name:"Tạo ảnh xem trước"}).click();
  const image=page.getByRole("img",{name:"Biểu đồ phân tích MOCK FPT"});
  await image.waitFor();
  await page.waitForFunction(()=>[...document.images].some(item=>item.complete&&item.naturalWidth>0));
  await screenshot("telegram");
  await page.setViewportSize({width:390,height:844});
  await go("Tổng quan Watchlist","Theo nhóm ngành");
  need(await page.evaluate(()=>document.documentElement.scrollWidth<=390),"Unexpected page-level horizontal overflow");
  await screenshot("mobile");
  need(mutations===6,"Only five Watchlist edits and the explicit backtest POST are expected");
  need(errors.length===0,JSON.stringify(errors));
  await page.evaluate(() => console.info("BOT_TREND E2E PASS: 8 screenshots, 0 console errors, 6 explicit database/replay actions"));
  return {passed:true,screenshots:8,consoleErrors:errors.length,mutations};
};
