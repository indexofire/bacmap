<script setup lang="ts">
import { computed } from 'vue'
import { useRoute } from 'vue-router'
import AppShell from './components/AppShell.vue'

const route = useRoute()
// 登录页是裸页面：不渲染导航外壳（外壳会请求统计接口，未登录时触发 401 循环）。
// `!route.name` = 路由尚未解析（首帧 START_LOCATION）：此时同样不能挂外壳，
// 否则会在跳转到 /console/login 之前先发一轮 401 请求，形成"登录页刷新 N 次"。
const bare = computed(() => route.meta.bare === true || !route.name)
</script>

<template>
  <RouterView v-if="bare" />
  <AppShell v-else />
</template>
