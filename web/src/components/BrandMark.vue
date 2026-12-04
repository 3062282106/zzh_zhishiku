<script setup>
import logo from "../assets/zhixu-mark.webp";

defineProps({ size: { type: Number, default: 26 } });
</script>

<template>
  <img class="brand-mark" :src="logo" :width="size" :height="size" alt="" aria-hidden="true">
</template>

<style scoped>
.brand-mark { display: block; flex: none; object-fit: contain; }
</style>
