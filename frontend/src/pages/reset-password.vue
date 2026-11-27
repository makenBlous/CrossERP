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

const route = useRoute()

const token = ref(typeof route.query.token === 'string' ? route.query.token : '')
const newPassword = ref('')
const confirmPassword = ref('')
const isPasswordVisible = ref(false)
const isConfirmVisible = ref(false)
const submitting = ref(false)
const errorMessage = ref('')
const completed = ref(false)

watch(
  () => route.query.token,
  value => {
    if (typeof value === 'string')
      token.value = value
  },
)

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
  completed.value = false

  const trimmedToken = token.value.trim()
  if (isRealModule('auth') && !trimmedToken) {
    errorMessage.value = '请输入重置令牌'

    return
  }

  if (!newPassword.value || !confirmPassword.value) {
    errorMessage.value = '请输入并确认新密码'

    return
  }

  if (newPassword.value !== confirmPassword.value) {
    errorMessage.value = '两次输入的新密码不一致'

    return
  }

  if (!isRealModule('auth')) {
    newPassword.value = ''
    confirmPassword.value = ''
    completed.value = true

    return
  }

  submitting.value = true
  try {
    await httpRequest<{ id: string; status: string }>(
      'POST',
      '/api/v1/auth/reset-password',
      {
        body: {
          token: trimmedToken,
          newPassword: newPassword.value,
        },
        skipAuthRedirect: true,
      },
    )

    newPassword.value = ''
    confirmPassword.value = ''
    completed.value = true
  }
  catch (error: unknown) {
    errorMessage.value = error instanceof FlowError || error instanceof Error
      ? error.message
      : '重置密码失败，请确认令牌是否有效'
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
            重置密码
          </h4>
          <p class="mb-0">
            请输入一次性重置令牌并设置您的新密码。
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
            v-if="completed"
            type="success"
            variant="tonal"
            class="mb-4"
          >
            {{ isRealModule('auth') ? '密码已重置，请使用新密码重新登录。' : '密码已重置（演示模式），请返回登录页进入系统。' }}
          </VAlert>

          <VForm @submit.prevent="submit">
            <VRow>
              <VCol cols="12">
                <AppTextField
                  v-model="token"
                  autofocus
                  label="重置令牌"
                  placeholder="请输入一次性重置令牌"
                />
              </VCol>

              <VCol cols="12">
                <AppTextField
                  v-model="newPassword"
                  label="新密码"
                  placeholder="············"
                  :type="isPasswordVisible ? 'text' : 'password'"
                  autocomplete="new-password"
                  :append-inner-icon="isPasswordVisible ? 'tabler-eye-off' : 'tabler-eye'"
                  @click:append-inner="isPasswordVisible = !isPasswordVisible"
                />
              </VCol>

              <VCol cols="12">
                <AppTextField
                  v-model="confirmPassword"
                  label="确认新密码"
                  placeholder="············"
                  :type="isConfirmVisible ? 'text' : 'password'"
                  autocomplete="new-password"
                  :append-inner-icon="isConfirmVisible ? 'tabler-eye-off' : 'tabler-eye'"
                  @click:append-inner="isConfirmVisible = !isConfirmVisible"
                />
              </VCol>

              <VCol cols="12">
                <VBtn
                  block
                  type="submit"
                  :loading="submitting"
                  :disabled="submitting"
                >
                  确认重置密码
                </VBtn>
              </VCol>

              <VCol
                v-if="completed"
                cols="12"
              >
                <VBtn
                  block
                  color="success"
                  variant="tonal"
                  to="/login"
                >
                  返回登录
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
