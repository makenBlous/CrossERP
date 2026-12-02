export const paginationMeta = <T extends { page: number; itemsPerPage: number }>(options: T, total: number) => {
  const start = (options.page - 1) * options.itemsPerPage + 1
  const end = Math.min(options.page * options.itemsPerPage, total)

  return total === 0
    ? '暂无记录，共 0 条'
    : `显示第 ${start} 至 ${end} 条，共 ${total} 条`
}
