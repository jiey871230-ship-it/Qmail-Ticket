const { getAllTickets } = require('../../utils/cloud')

Page({
  data: {
    tickets: [],
    groupedTickets: [],
    totalAmount: '0.00',
    loading: true,
  },

  onShow() { this.loadTickets() },

  async loadTickets() {
    this.setData({ loading: true })
    try {
      const tickets = await getAllTickets()
      const totalAmount = tickets.reduce((sum, t) => sum + t.amount, 0).toFixed(2)
      this.setData({
        tickets,
        groupedTickets: this._groupByMonth(tickets),
        totalAmount,
        loading: false,
      })
    } catch (e) {
      console.error('加载票据失败:', e)
      this.setData({ loading: false })
    }
  },

  _groupByMonth(tickets) {
    const map = {}
    tickets.forEach(t => {
      const hasValidDate = t.travelDate && t.travelDate.length >= 7
      const key = hasValidDate ? t.travelDate.substring(0, 7) : '0000-00'
      const label = hasValidDate
        ? `${key.substring(0, 4)}年${key.substring(5, 7)}月`
        : '待核对票据'
      if (!map[key]) {
        map[key] = { key, month: label, tickets: [] }
      }
      map[key].tickets.push(t)
    })
    return Object.values(map).sort((a, b) => a.key.localeCompare(b.key))
  },

  goExport() { wx.switchTab({ url: '/pages/export/export' }) },
})
