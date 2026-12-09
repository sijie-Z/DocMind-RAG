<template>
  <div>
    <AdminDashboard v-if="userStore.isSuperuser" />
    <UserDashboard v-else />
  </div>
</template>

<script setup lang="ts">
import { defineAsyncComponent } from 'vue'
import { useUserStore } from '@/stores/user'

// 批次 52：角色工作台按需加载——超管与学生/成员工作台各自带图表（echarts），
// 静态双导入会让两种角色的图表代码都进入 dashboard 路由 chunk。
const AdminDashboard = defineAsyncComponent(() => import('./admin.vue'))
const UserDashboard = defineAsyncComponent(() => import('./user.vue'))

const userStore = useUserStore()
</script>
