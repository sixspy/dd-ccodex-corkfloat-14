const ViewShipDesk = {
  props: ["canWrite"],
  data() {
    const d = new Date();
    const today = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(
      d.getDate()
    ).padStart(2, "0")}`;
    return {
      stacks: [],
      orders: [],
      manifests: [],
      err: "",
      msg: "",
      busyCode: "",
      sh: { order_code: "", stack_id: null, grains_out: 100, customer: "精品酒窖C001" },
      am: { order_code: "", stack_id: null, grains_out: 100, customer: "精品酒窖C001", biz_date: today },
    };
  },
  async mounted() {
    await this.load();
  },
  methods: {
    async load() {
      try {
        const [a, b, c] = await Promise.all([
          CorkApi.stacks(),
          CorkApi.ships(),
          CorkApi.alignManifests(),
        ]);
        this.stacks = a.items || [];
        this.orders = b.items || [];
        this.manifests = c.items || [];
        if (!this.sh.stack_id && this.stacks.length) this.sh.stack_id = this.stacks[0].id;
        if (!this.am.stack_id && this.stacks.length) this.am.stack_id = this.stacks[0].id;
        this.err = "";
      } catch (e) {
        this.err = e.message;
      }
    },
    badgeStyle(status) {
      if (status === "已对齐") return "background:#d4ebe4;color:#1a5248";
      if (status === "意向") return "background:#fbecc9;color:#8a5a00";
      return "background:#e6e2d8;color:#6b6252";
    },
    async createIntent() {
      if (!this.canWrite) return;
      this.err = "";
      this.msg = "";
      try {
        const r = await CorkApi.alignCreate(this.am);
        this.msg = `对齐意图联单 ${r.item.manifest_code} 已生成：确认前托盘扣减保持原值`;
        this.am.order_code = "";
        await this.load();
      } catch (e) {
        this.err = e.message;
      }
    },
    async confirmManifest(code) {
      if (!this.canWrite) return;
      this.err = "";
      this.msg = "";
      this.busyCode = code;
      try {
        const r = await CorkApi.alignConfirm(code);
        this.msg = `联单 ${code} 已确认：出库粒数单 ${r.ship_order.order_code} 与托盘流水 ${r.pallet_flow.flow_code} 同笔写入、业务日 ${r.item.biz_date} 对齐`;
        await this.load();
      } catch (e) {
        this.err = `对齐被拦截：${e.message}`;
        await this.load();
      } finally {
        this.busyCode = "";
      }
    },
    async cancelManifest(code) {
      if (!this.canWrite) return;
      this.err = "";
      this.msg = "";
      try {
        await CorkApi.alignCancel(code);
        this.msg = `联单 ${code} 已撤销`;
        await this.load();
      } catch (e) {
        this.err = e.message;
      }
    },
    async ship() {
      if (!this.canWrite) return;
      this.err = "";
      this.msg = "";
      try {
        await CorkApi.ship(this.sh);
        this.msg = "已扣垛出库（粒数单与托盘流水同笔提交）";
        this.sh.order_code = "";
        await this.load();
      } catch (e) {
        this.err = e.message;
      }
    },
  },
  template: `
  <div>
    <div class="panel">
      <h2>出库粒数 · 对齐联单（cf_f14 主链路）</h2>
      <p style="font-size:.85rem;color:#5a6b60;margin-bottom:.6rem;line-height:1.6">
        先「生成对齐意图联单」：此阶段只立联单，<b>托盘扣减列保持原值</b>；
        再「确认对齐」：出库粒数单与托盘扣减流水在同一事务同笔写入，任一报错两侧全撤。
        联单上的出库单号与托盘流水必须是<b>同一业务日</b>，错日不算收口。
      </p>
      <div class="form-row"><label>出库粒数单号</label><input v-model="am.order_code" :disabled="!canWrite" placeholder="如 SH-F14-001" /></div>
      <div class="form-row"><label>垛 id（托盘）</label>
        <select v-model.number="am.stack_id" :disabled="!canWrite" style="width:100%;padding:.5rem;border:1px solid #c9bda8;border-radius:6px">
          <option v-for="s in stacks" :key="s.id" :value="s.id">{{s.id}} · {{s.stack_code}}（余 {{s.grain_remain}}）</option>
        </select>
      </div>
      <div class="form-row"><label>对齐粒数</label><input type="number" v-model.number="am.grains_out" :disabled="!canWrite" /></div>
      <div class="form-row"><label>客户</label><input v-model="am.customer" :disabled="!canWrite" /></div>
      <div class="form-row"><label>业务日（同一业务日口径）</label><input type="date" v-model="am.biz_date" :disabled="!canWrite" /></div>
      <button class="btn" :disabled="!canWrite" @click="createIntent">生成对齐意图联单</button>
    </div>

    <div class="panel">
      <h2>对齐联单台账</h2>
      <table class="data">
        <thead><tr><th>联单号</th><th>业务日</th><th>出库单号</th><th>粒数</th><th>状态</th><th>操作</th></tr></thead>
        <tbody>
          <tr v-for="m in manifests" :key="m.manifest_code">
            <td>{{m.manifest_code}}</td>
            <td>{{m.biz_date}}</td>
            <td>{{m.order_code}}</td>
            <td>{{m.grains_out}}</td>
            <td><span class="badge" :style="badgeStyle(m.status)">{{m.status}}</span></td>
            <td>
              <button v-if="m.status==='意向'" class="btn" style="padding:.3rem .6rem;font-size:.8rem"
                      :disabled="!canWrite || busyCode===m.manifest_code" @click="confirmManifest(m.manifest_code)">确认对齐</button>
              <button v-if="m.status==='意向'" class="btn ghost" style="padding:.3rem .6rem;font-size:.8rem;margin-left:.3rem"
                      :disabled="!canWrite" @click="cancelManifest(m.manifest_code)">撤销</button>
              <span v-else style="font-size:.8rem;color:#5a6b60">{{m.aligned_at ? '已写入两侧' : '—'}}</span>
            </td>
          </tr>
          <tr v-if="!manifests.length"><td colspan="6" style="color:#7a8a80;text-align:center;padding:1rem">暂无对齐联单</td></tr>
        </tbody>
      </table>
    </div>

    <div class="cols-2">
      <div class="panel">
        <h2>可发垛位（托盘台账余粒）</h2>
        <table class="data">
          <thead><tr><th>id</th><th>垛号</th><th>余粒</th></tr></thead>
          <tbody>
            <tr v-for="s in stacks" :key="s.id">
              <td>{{s.id}}</td><td>{{s.stack_code}}</td><td>{{s.grain_remain}}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <div class="panel">
        <h2>出库粒数单</h2>
        <table class="data">
          <thead><tr><th>单号</th><th>业务日</th><th>粒数</th><th>联单</th></tr></thead>
          <tbody>
            <tr v-for="o in orders" :key="o.id">
              <td>{{o.order_code}}</td><td>{{o.biz_date || '—'}}</td><td>{{o.grains_out}}</td>
              <td style="font-size:.76rem">{{o.manifest_code || '直接出库'}}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <div class="panel">
      <h2>直接扣垛发运（旧入口 · 同笔记账）</h2>
      <p style="font-size:.85rem;color:#5a6b60;margin-bottom:.6rem">不经联单的直接出库仍走「粒数单 + 托盘扣减」同一事务；新业务请优先使用上方对齐联单。</p>
      <div class="form-row"><label>出库单号</label><input v-model="sh.order_code" :disabled="!canWrite" /></div>
      <div class="form-row"><label>垛 id</label><input type="number" v-model.number="sh.stack_id" :disabled="!canWrite" /></div>
      <div class="form-row"><label>扣减粒数</label><input type="number" v-model.number="sh.grains_out" :disabled="!canWrite" /></div>
      <div class="form-row"><label>客户</label><input v-model="sh.customer" :disabled="!canWrite" /></div>
      <button class="btn ghost" :disabled="!canWrite" @click="ship">扣垛发运</button>
    </div>

    <p v-if="msg" style="color:#1f6b5c;line-height:1.6">{{msg}}</p>
    <p v-if="err" class="err" style="line-height:1.6">{{err}}</p>
  </div>
  `,
};
