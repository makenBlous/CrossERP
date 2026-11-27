<script setup lang="ts">
import NavBarI18n from '@core/components/I18n.vue'
import { useGenerateImageVariant } from '@core/composable/useGenerateImageVariant'
import { VNodeRenderer } from '@layouts/components/VNodeRenderer'
import { themeConfig } from '@themeConfig'
import authV2LoginIllustrationBorderedDark from '@images/pages/auth-v2-login-illustration-bordered-dark.png'
import authV2LoginIllustrationBorderedLight from '@images/pages/auth-v2-login-illustration-bordered-light.png'
import authV2LoginIllustrationDark from '@images/pages/auth-v2-login-illustration-dark.png'
import authV2LoginIllustrationLight from '@images/pages/auth-v2-login-illustration-light.png'
import authV2MaskDark from '@images/pages/misc-mask-dark.png'
import authV2MaskLight from '@images/pages/misc-mask-light.png'
import { httpRequest, isRealModule } from '@/api/http'
import NavbarThemeSwitcher from '@/layouts/components/NavbarThemeSwitcher.vue'
import { FlowError } from '@/mocks/services/errors'

definePage({
  meta: {
    layout: 'blank',
    public: true,
    unauthenticatedOnly: true,
  },
})

const username = ref('')
const submitting = ref(false)
const errorMessage = ref('')
const submitted = ref(false)
const resetToken = ref<string | null>(null)

const authThemeImg = useGenerateImageVariant(
  authV2LoginIllustrationLight,
  authV2LoginIllustrationDark,
  authV2LoginIllustrationBorderedLight,
  authV2LoginIllustrationBorderedDark,
  true,
)

const authThemeMask = useGenerateImageVariant(authV2MaskLight, authV2MaskDark)

async function submit() {
  errorMessage.value = ''
  submitted.value = false
  resetToken.value = null

  const trimmedUsername = username.value.trim()
  if (!trimmedUsername) {
    errorMessage.value = '请输入用户名'

    return
  }

  if (!isRealModule('auth')) {
    submitted.value = true

    return
  }

  submitting.value = true
  try {
    const response = await httpRequest<{ status: string; resetToken?: string }>(
      'POST',
      '/api/v1/auth/forgot-password',
      {
        body: { username: trimmedUsername },
        skipAuthRedirect: true,
      },
    )

    submitted.value = true
    if (typeof response.resetToken === 'string' && response.resetToken.length > 0)
      resetToken.value = response.resetToken
  }
  catch (error: unknown) {
    errorMessage.value = error instanceof FlowError || error instanceof Error
      ? error.message
      : '申请重置密码失败，请稍后重试'
  }
  finally {
    submitting.value = false
  }
}
</script>

<template>
  <div class="auth-logo d-flex align-center gap-x-3">
    <VNodeRenderer :nodes="themeConfig.app.logo" />
    <h1
      class="auth-title"
      style="text-transform: none;"
    >
      CrossERP
    </h1>
    <VSpacer />
    <NavbarThemeSwitcher />
    <NavBarI18n
      v-if="themeConfig.app.i18n.langConfig?.length"
      :languages="themeConfig.app.i18n.langConfig"
    />
  </div>

  <VRow
    no-gutters
    class="auth-wrapper bg-surface"
  >
    <VCol
      md="8"
      class="d-none d-md-flex"
    >
      <div class="position-relative bg-background w-100 me-0">
        <div
          class="d-flex align-center justify-center w-100 h-100"
          style="padding-inline: 6.25rem;"
        >
          <VImg
            max-width="613"
            :src="authThemeImg"
            class="auth-illustration mt-16 mb-2"
          />
        </div>

        <img
          class="auth-footer-mask flip-in-rtl"
          :src="authThemeMask"
          alt=""
          height="280"
          width="100"
        >
      </div>
    </VCol>

    <VCol
      cols="12"
      md="4"
      class="auth-card-v2 d-flex align-center justify-center"
    >
      <VCard
        flat
        :max-width="500"
        class="mt-12 mt-sm-0 pa-6 w-100"
      >
        <VCardText>
          <h4 class="text-h4 mb-1">
            忘记密码
          </h4>
          <p class="mb-0">
            输入您的登录用户名，申请一次性密码重置令牌。
          </p>
        </VCardText>

        <VCardText>
          <VAlert
            v-if="errorMessage"
            type="error"
            variant="tonal"
            class="mb-4"
          >
            {{ errorMessage }}
          </VAlert>

          <VAlert
            v-if="submitted"
            type="success"
            variant="tonal"
            class="mb-4"
          >
            <template v-if="!isRealModule('auth')">
              已模拟提交密码重置申请，请前往重置密码页面设置新密码。
            </template>
            <template v-else-if="resetToken">
              已生成一次性重置令牌（请妥善保管并尽快使用）：<code>{{ resetToken }}</code>
            </template>
            <template v-else>
              密码重置申请已受理，请查收重置指引或联系系统管理员。
            </template>
          </VAlert>

          <VForm @submit.prevent="submit">
            <VRow>
              <VCol cols="12">
                <AppTextField
                  v-model="username"
                  autofocus
                  label="用户名"
                  placeholder="linxia"
                />
              </VCol>

              <VCol cols="12">
                <VBtn
                  block
                  type="submit"
                  :loading="submitting"
                  :disabled="submitting"
                >
                  申请重置密码
                </VBtn>
              </VCol>

              <VCol
                v-if="submitted && (resetToken || !isRealModule('auth'))"
                cols="12"
              >
                <VBtn
                  block
                  color="success"
                  variant="tonal"
                  :to="resetToken ? { path: '/reset-password', query: { token: resetToken } } : '/reset-password'"
                >
                  前往重置密码
                </VBtn>
              </VCol>

              <VCol
                cols="12"
                class="text-center"
              >
                <RouterLink
                  class="text-primary d-inline-flex align-center justify-center"
                  to="/login"
                >
                  <VIcon
                    icon="tabler-chevron-left"
                    size="20"
                    class="me-1"
                  />
                  <span>返回登录</span>
                </RouterLink>
              </VCol>
            </VRow>
          </VForm>
        </VCardText>
      </VCard>
    </VCol>
  </VRow>
</template>

<style lang="scss">
@use "@core/scss/template/pages/page-auth";
</style>
