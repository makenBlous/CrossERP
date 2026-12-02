<script setup lang="ts">
const isRealApi = import.meta.env.VITE_API_MODE === 'real'
</script>

<template>
  <div
    class="h-100 d-flex align-center justify-space-between flex-wrap gap-2"
    style="padding-inline-end: 64px;"
  >
    <span class="text-medium-emphasis">
      © {{ new Date().getFullYear() }} CrossERP
    </span>
    <span class="text-medium-emphasis">
      {{ isRealApi ? 'CrossERP 跨境电商经营管理平台' : '静态原型 · 演示数据' }}
    </span>
  </div>
</template>
