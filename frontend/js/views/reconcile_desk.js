const ViewReconcileDesk = {
  props: ["canWrite"],
  data() {
    const d = new Date();
    const today = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(
      d.getDate()
    ).padStart(2, "0")}`;
    return {
      report: null,
      findings: [],
      summary: {},
      bizDate: "",
      err: "",
      loading: false,
    };
  },
  async mounted() {
    await this.load();
  },
  methods: {
    async load() {
      this.loading = true;
      this.err = "";
      try {
        const [r, m] = await Promise.all([
          CorkApi.alignReconcile(this.bizDate || null),
          CorkApi.alignMirages(this.bizDate || null),
        ]);
        this.report = r.data;
        this.summary = r.data.summary || {};
        this.findings = m.items || [];
      } catch (e) {
        this.err = e.message;
      } finally {
        this.loading = false;
      }
    },
    clearDate() {
      this.bizDate = "";
      this.load();
    },
    kindStyle(kind) {
      if (kind === "已出库假象" || kind === "已扣托假象") return "background:#fdecea;color:#a33";
      if (kind === "联单已齐假象") return "background:#fbecc9;color:#8a5a00";
      if (kind === "错日对齐") return "background:#f3e3f7;color:#7a2d8f";
      return "background:#d4ebe4;color:#1a5248";
    },
    verdict(item) {
      if (item.aligned_ok) return { text: "同笔同日已收口", style: "background:#d4ebe4;color:#1a5248" };
      if (item.mirage) return { text: item.mirage, style: this.kindStyle(item.mirage) };
      if (item.status === "意向") return { text: "待确认", style: "background:#eef2f0;color:#4a5c52" };
      if (item.status === "已撤销") return { text: "已撤销", style: "background:#e6e2d8;color:#6b6252" };
      return { text: "未收口", style: "background:#fdecea;color:#a33" };
    },
  },
  template: `
  <div>
    <div class="panel">
      <h2>出库托盘对账页 · cf_f14</h2>
      <p style="font-size:.85rem;color:#5a6b60;margin-bottom:.7rem;line-height:1.6">
        抽盘口径：出库粒数单号与托盘流水必须在<b>同一张对齐联单</b>上对上
        <b>同一业务日、同一粒数</b>才计收口；出库成功托盘悬空、托盘已扣无粒数单、
        联单自称已齐而两侧缺账、错日对齐，一律点名不算收口。
      </p>
      <div style="display:flex;gap:.6rem;align-items:center;flex-wrap:wrap">
        <label style="font-size:.85rem;color:#4a5c52">业务日筛选</label>
        <input type="date" v-model="bizDate" style="padding:.45rem;border:1px solid #c9bda8;border-radius:6px" />
        <button class="btn" style="padding:.45rem .9rem" @click="load">查询</button>
        <button class="btn ghost" style="padding:.45rem .9rem" @click="clearDate">全部业务日</button>
        <button class="btn ghost" style="padding:.45rem .9rem" :disabled="loading" @click="load">{{loading ? '核对中…' : '重新核对'}}</button>
      </div>
      <div class="cols-2" style="margin-top:.8rem;grid-template-columns:repeat(3,1fr)">
        <div class="stat"><span>已收口联单</span><strong style="color:#1f6b5c">{{summary.closed_aligned || 0}}</strong></div>
        <div class="stat"><span>待确认意向</span><strong>{{summary.intent_pending || 0}}</strong></div>
        <div class="stat"><span>已出库假象</span><strong style="color:#a33">{{summary.outbound_mirage || 0}}</strong></div>
        <div class="stat"><span>已扣托假象</span><strong style="color:#a33">{{summary.pallet_mirage || 0}}</strong></div>
        <div class="stat"><span>联单已齐假象</span><strong style="color:#8a5a00">{{summary.false_complete || 0}}</strong></div>
        <div class="stat"><span>错日对齐</span><strong style="color:#7a2d8f">{{summary.cross_day || 0}}</strong></div>
      </div>
    </div>

    <div class="panel" v-if="findings.length">
      <h2>假象与异常点名（{{findings.length}}）</h2>
      <table class="data">
        <thead><tr><th>类别</th><th>单据/联单</th><th>说明</th></tr></thead>
        <tbody>
          <tr v-for="(f, i) in findings" :key="i">
            <td><span class="badge" :style="kindStyle(f.kind)">{{f.kind}}</span></td>
            <td style="font-family:monospace;font-size:.82rem">{{f.ref}}</td>
            <td style="font-size:.84rem;color:#4a5c52;line-height:1.5">{{f.reason}}</td>
          </tr>
        </tbody>
      </table>
    </div>
    <div class="panel" v-else>
      <h2>假象与异常点名</h2>
      <p style="color:#1f6b5c;font-size:.9rem">未发现三类假象或错日对齐：两侧账实相符。</p>
    </div>

    <div class="panel">
      <h2>联单三方核对明细</h2>
      <table class="data">
        <thead>
          <tr>
            <th>对齐联单</th><th>业务日</th><th>出库粒数单</th><th>粒数单(粒/日)</th>
            <th>托盘流水</th><th>托盘(粒/日)</th><th>同量</th><th>同日</th><th>结论</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="it in (report ? report.items : [])" :key="it.manifest_code">
            <td style="font-family:monospace;font-size:.78rem">{{it.manifest_code}}</td>
            <td>{{it.biz_date}}</td>
            <td>{{it.order_code}}</td>
            <td>{{it.has_ship ? it.ship_grains + ' / ' + it.ship_biz_date : '缺失'}}</td>
            <td style="font-family:monospace;font-size:.76rem">{{it.flow_code || '缺失'}}</td>
            <td>{{it.has_flow ? it.flow_grains + ' / ' + it.flow_biz_date : '缺失'}}</td>
            <td>{{it.count_match ? '✓' : '✗'}}</td>
            <td>{{it.same_day ? '✓' : '✗'}}</td>
            <td><span class="badge" :style="verdict(it).style">{{verdict(it).text}}</span></td>
          </tr>
          <tr v-if="!report || !report.items.length"><td colspan="9" style="color:#7a8a80;text-align:center;padding:1rem">暂无联单数据</td></tr>
        </tbody>
      </table>
    </div>
    <p v-if="err" class="err">{{err}}</p>
  </div>
  `,
};
