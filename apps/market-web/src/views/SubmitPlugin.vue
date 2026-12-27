<template>
  <div class="submit-plugin-page">
    <n-layout-header class="page-header">
      <div class="header-content">
        <div class="header-left">
          <n-button tag="a" href="/" quaternary circle aria-label="返回插件市场">
            <template #icon>
              <n-icon><arrow-back /></n-icon>
            </template>
          </n-button>
          <div>
            <h1>提交插件</h1>
            <p>提交到社区市场，可选择社区源 CDN 加速服务。</p>
          </div>
        </div>
        <div class="header-right">
          <n-dropdown
            v-if="
              activeMode === 'git' && !isLocalAdminDirectSubmit && availableProviders.length > 0
            "
            trigger="click"
            :options="providerDropdownOptions"
            @select="handleSelectProvider"
          >
            <n-button
              secondary
              class="platform-switcher-btn"
              :disabled="submitting"
              aria-label="切换代码托管平台"
            >
              <template #icon>
                <git-provider-icon :provider="selectedProvider" :size="16" />
              </template>
              <span class="platform-switcher-label">{{ selectedProviderLabel }}</span>
              <n-icon class="platform-switcher-caret" :size="14">
                <chevron-down-outline />
              </n-icon>
            </n-button>
          </n-dropdown>
          <theme-mode-button circle />
          <n-button
            v-if="!currentUser && isLocalMode && !hasEnabledOAuthLogin"
            tag="a"
            href="/admin"
            type="primary"
          >
            管理员登录
          </n-button>
          <n-button
            v-else-if="!currentUser && activeMode === 'zip'"
            type="primary"
            @click="showAuth = true"
            >登录</n-button
          >
          <n-button
            v-else-if="!currentUser && hasEnabledOAuthLogin"
            type="primary"
            @click="connectSelectedProvider"
          >
            <template #icon>
              <git-provider-icon :provider="selectedProvider" :size="16" />
            </template>
            {{ selectedProviderLabel }} 登录
          </n-button>
        </div>
      </div>
    </n-layout-header>

    <main class="submit-content">
      <section class="submit-aside">
        <n-card :bordered="false" class="info-panel">
          <h2>上架规则</h2>
          <p v-if="submissionBlock">{{ submissionBlock }}</p>
          <template v-if="activeMode === 'zip'">
            <p>纯 ZIP 插件无需绑定 Git 仓库，审查通过后由社区源 CDN 直接提供下载。</p>
            <p>请使用 AstrBot &gt;= v4.27.0 客户端安装，后续版本也需上传 ZIP。</p>
          </template>
          <template v-else>
            <p v-if="isLocalMode">
              当前为本地自用模式，管理员登录后可直接填写受支持平台的公开 Git
              仓库地址并自动读取元数据。
            </p>
            <p v-else>
              普通邮箱注册用户可先浏览、点赞与评论；提交或上架插件前需绑定至少一个 OAuth 账号或安装
              GitHub App 授权组织仓库，成为开发者并校验仓库归属。
            </p>
            <ul>
              <li>仓库必须是 GitHub、GitLab、Gitee、AtomGit 或 Gitea 上的公开 HTTPS 仓库。</li>
              <li>插件名须以 astrbot_plugin_ 开头，允许大小写混用，不支持短横线。</li>
            </ul>
            <p class="rule-tip">
              {{
                isLocalMode
                  ? "输入仓库地址后点击“读取信息”可自动填充插件字段，确认后即可提交。"
                  : "连接受支持的 Git 平台后选择你可管理的插件仓库（团队组织仓库可通过 GitHub App 授权），信息会自动填充，确认后即可提交。"
              }}
            </p>
          </template>
        </n-card>
      </section>

      <section class="submit-main">
        <n-card :bordered="false" class="form-card">
          <template #header>
            <div class="form-title">
              <h2>插件信息</h2>
              <div class="form-title-actions">
                <n-button
                  v-if="activeMode === 'git' && showGithubOneClickImport"
                  class="import-metadata-btn"
                  size="small"
                  type="primary"
                  secondary
                  :disabled="submitting"
                  @click="openBatchImportModal"
                >
                  <template #icon>
                    <git-provider-icon provider="github" :size="15" />
                  </template>
                  一键导入已有插件
                </n-button>
                <n-tag v-if="currentUser" type="success" :bordered="false">
                  已登录：{{
                    currentUser.public_username ||
                    currentUser.github_login ||
                    currentUser.internal_username ||
                    currentUser.login
                  }}
                </n-tag>
                <n-tag
                  v-else-if="isLocalMode && !hasEnabledOAuthLogin"
                  type="warning"
                  :bordered="false"
                >
                  请先登录管理员账号
                </n-tag>
                <n-tag v-else-if="activeMode === 'zip'" type="warning" :bordered="false"
                  >请先登录</n-tag
                >
                <n-tag v-else-if="isLocalMode" type="warning" :bordered="false">
                  请先登录管理员账号
                </n-tag>
                <n-tag v-else-if="!hasEnabledOAuthLogin" type="warning" :bordered="false"
                  >OAuth 登录未开启</n-tag
                >
                <n-tag v-else type="warning" :bordered="false">需要开发者登录</n-tag>
              </div>
            </div>
          </template>

          <NTabs v-model:value="activeMode" type="line" animated>
            <NTabPane name="git" tab="Git 仓库发布">
              <n-alert v-if="!canSubmitGit" type="warning" :bordered="false" class="mode-alert">
                Git 仓库发布需要开发者或管理员权限，并确认当前账号已获得插件提交权限。
              </n-alert>
              <n-form
                ref="formRef"
                :model="formData"
                :rules="rules"
                label-placement="top"
                :disabled="!canSubmitGit"
              >
                <n-grid :x-gap="16" :y-gap="10" :cols="2" responsive="screen">
                  <n-grid-item
                    v-if="!isLocalAdminDirectSubmit && delegatedSubmissionGrants.length"
                    span="2"
                  >
                    <n-form-item label="发布归属">
                      <div class="owner-scope-field">
                        <n-select
                          :value="selectedOwnerKey"
                          :options="ownerScopeOptions"
                          :disabled="submitting"
                          data-testid="submission-owner-select"
                          @update:value="handleOwnerScopeChange"
                        />
                        <p
                          v-if="selectedDelegatedGrant"
                          class="repository-hint delegated-submit-hint"
                        >
                          提交后的插件将归属 @{{ selectedDelegatedGrant.owner_username }}
                          主号名下，并优先复用主号的 GitHub App 授权。
                        </p>
                      </div>
                    </n-form-item>
                  </n-grid-item>
                  <n-grid-item span="2">
                    <n-form-item
                      :label="
                        isLocalAdminDirectSubmit
                          ? 'Git 插件仓库地址'
                          : `选择 ${selectedProviderLabel} 插件仓库`
                      "
                      path="repo"
                    >
                      <div class="repository-section">
                        <n-input-group v-if="isLocalAdminDirectSubmit">
                          <n-input
                            v-model:value="formData.repo"
                            placeholder="https://github.com/owner/astrbot_plugin_example 或 gitlab/gitee/atomgit/gitea"
                            :disabled="submitting"
                            :input-props="{
                              name: 'plugin-repo',
                              autocomplete: 'off',
                              spellcheck: 'false',
                            }"
                          />
                          <n-button
                            :loading="metadataLoading"
                            :disabled="submitting || !formData.repo.trim()"
                            @click="() => fetchMetadataFromRepo(false)"
                          >
                            读取信息
                          </n-button>
                          <n-button
                            type="primary"
                            secondary
                            :loading="metadataLoading"
                            :disabled="submitting || !formData.repo.trim()"
                            @click="() => fetchMetadataFromRepo(true)"
                          >
                            一键导入
                          </n-button>
                        </n-input-group>
                        <template v-else>
                          <div class="repository-picker">
                            <n-select
                              :value="selectedRepositoryId"
                              :options="repositoryOptions"
                              :loading="repositoriesLoading"
                              :disabled="
                                !currentUser ||
                                needsOAuthBinding ||
                                needsProviderConnection ||
                                submitting
                              "
                              filterable
                              placeholder="搜索或选择 astrbot_plugin_ 开头的仓库"
                              :aria-label="`选择 ${selectedProviderLabel} 插件仓库`"
                              @update:value="selectRepository"
                              @update:show="refreshRepositoriesOnOpen"
                            />
                          </div>
                          <n-alert
                            v-if="restrictedOrganizations.length"
                            type="warning"
                            :bordered="false"
                            class="restricted-orgs-alert"
                          >
                            以下 GitHub 组织限制了第三方 OAuth 应用访问：{{
                              restrictedOrganizations.join("、")
                            }}。这些组织下的仓库暂未显示，可在 GitHub 组织设置中放行 OAuth
                            应用，或改用 GitHub App 授权组织仓库。
                            <div v-if="githubAppAvailable" class="connect-actions">
                              <n-button
                                class="connect-github"
                                size="small"
                                secondary
                                type="primary"
                                @click="installGithubApp"
                              >
                                安装 GitHub App 授权组织仓库
                              </n-button>
                            </div>
                          </n-alert>
                          <n-alert v-if="needsOAuthBinding" type="warning" :bordered="false">
                            当前账号尚未绑定 OAuth 身份或安装 GitHub App。绑定至少一个 OAuth
                            账号或安装 GitHub App 授权组织仓库成为开发者后，即可提交与上架插件。
                            <div class="connect-actions">
                              <n-button
                                v-for="item in enabledOAuthProviders"
                                :key="item.provider"
                                class="connect-github"
                                :type="
                                  item.provider === enabledOAuthProviders[0]?.provider
                                    ? 'primary'
                                    : 'default'
                                "
                                @click="connectProvider(item.provider)"
                              >
                                <template #icon>
                                  <git-provider-icon :provider="item.provider" :size="15" />
                                </template>
                                连接 {{ item.label }}
                              </n-button>
                              <n-button
                                v-if="githubAppAvailable"
                                class="connect-github"
                                :type="enabledOAuthProviders.length ? 'default' : 'primary'"
                                @click="installGithubApp"
                              >
                                <template #icon>
                                  <git-provider-icon provider="github" :size="15" />
                                </template>
                                安装 GitHub App 授权组织仓库
                              </n-button>
                              <n-button
                                class="connect-github"
                                tertiary
                                tag="a"
                                href="/settings/personal"
                                >前往个人设置</n-button
                              >
                            </div>
                          </n-alert>
                          <n-alert
                            v-else-if="needsProviderConnection"
                            type="info"
                            :bordered="false"
                          >
                            <template v-if="githubAppOnlyConnection">
                              通过 GitHub App
                              授权组织仓库后，即可选择你可管理的公开插件仓库，无需填写访问令牌。
                            </template>
                            <template v-else>
                              连接
                              {{ selectedProviderLabel }}
                              后即可选择你可管理的公开插件仓库，无需填写访问令牌。
                            </template>
                            <div class="connect-actions">
                              <n-button
                                v-if="showConnectProviderButton"
                                class="connect-github"
                                type="primary"
                                @click="connectSelectedProvider"
                              >
                                <template #icon>
                                  <git-provider-icon :provider="selectedProvider" :size="15" />
                                </template>
                                连接 {{ selectedProviderLabel }}
                              </n-button>
                              <n-button
                                v-if="selectedProvider === 'github' && githubAppAvailable"
                                class="connect-github"
                                :type="githubAppOnlyConnection ? 'primary' : 'default'"
                                :secondary="!githubAppOnlyConnection"
                                @click="installGithubApp"
                              >
                                安装 GitHub App 授权组织仓库
                              </n-button>
                            </div>
                          </n-alert>
                          <p
                            v-else-if="repositoriesError"
                            class="metadata-feedback is-error"
                            role="alert"
                          >
                            {{ repositoriesError }}
                          </p>
                          <p
                            v-else-if="currentUser && !repositoriesLoading && !repositories.length"
                            class="repository-hint"
                          >
                            没有找到可管理的公开 {{ selectedProviderLabel }} 插件仓库。仓库名需以
                            astrbot_plugin_ 开头。
                          </p>
                          <n-button
                            v-if="nextRepositoryPage"
                            size="small"
                            :loading="repositoriesLoading"
                            @click="loadRepositories(true)"
                            >继续加载仓库</n-button
                          >
                        </template>
                        <a
                          v-if="formData.repo"
                          :href="formData.repo"
                          target="_blank"
                          rel="noopener noreferrer"
                          class="repository-url"
                          >{{ formData.repo }}</a
                        >
                        <n-alert
                          v-if="showNonGithubDirectCloneHint"
                          type="info"
                          :bordered="false"
                          style="margin-top: 8px"
                        >
                          非 GitHub 仓库在未启用 CDN 时，AstrBot 端需升级至 v4.27.0
                          及以上版本才能直接从仓库安装；如需兼容旧版 AstrBot，建议开启社区源 CDN。
                        </n-alert>
                        <p v-if="metadataLoading" class="repository-hint" role="status">
                          正在读取插件信息…
                        </p>
                        <p v-if="metadataStatus.text" :class="metadataFeedbackClass">
                          {{ metadataStatus.text }}
                        </p>
                        <n-button
                          v-if="metadataStatus.type === 'error'"
                          size="small"
                          @click="() => fetchMetadataFromRepo()"
                          >重试读取信息</n-button
                        >
                      </div>
                    </n-form-item>
                  </n-grid-item>
                  <n-grid-item span="2 m:1">
                    <n-form-item label="插件名" path="name">
                      <n-input
                        v-model:value="formData.name"
                        placeholder="例如：astrbot_plugin_example…"
                        :input-props="{
                          name: 'plugin-name',
                          autocomplete: 'off',
                          spellcheck: 'false',
                        }"
                      />
                    </n-form-item>
                  </n-grid-item>
                  <n-grid-item span="2 m:1">
                    <n-form-item label="展示名称（可选）" path="display_name">
                      <n-input
                        v-model:value="formData.display_name"
                        placeholder="给用户看的名称…"
                        :input-props="{
                          name: 'plugin-display-name',
                          autocomplete: 'off',
                        }"
                      />
                    </n-form-item>
                  </n-grid-item>
                  <n-grid-item span="2">
                    <n-form-item label="插件简介" path="desc">
                      <n-input
                        v-model:value="formData.desc"
                        type="textarea"
                        placeholder="填写插件描述…"
                        :input-props="{
                          name: 'plugin-description',
                          autocomplete: 'off',
                        }"
                        :show-count="true"
                        :rows="4"
                        :resizable="false"
                      />
                    </n-form-item>
                  </n-grid-item>
                  <n-grid-item span="2">
                    <n-form-item label="卡片短描述（可选）" path="short_desc">
                      <n-input
                        v-model:value="formData.short_desc"
                        placeholder="可选，一句话介绍插件…"
                        :input-props="{ name: 'plugin-short-description', autocomplete: 'off' }"
                      />
                    </n-form-item>
                  </n-grid-item>
                  <n-grid-item span="2 m:1">
                    <n-form-item label="作者显示名" path="author">
                      <n-input
                        v-model:value="formData.author"
                        placeholder="默认建议与 GitHub 用户名一致…"
                        :input-props="{
                          name: 'plugin-author',
                          autocomplete: 'off',
                          spellcheck: 'false',
                        }"
                      />
                    </n-form-item>
                  </n-grid-item>
                  <n-grid-item span="2 m:1">
                    <n-form-item label="官方分类（可选）" path="category">
                      <n-select
                        v-model:value="formData.category"
                        :options="pluginCategoryOptions"
                        placeholder="不选择则归为其他…"
                        aria-label="官方分类"
                      />
                    </n-form-item>
                  </n-grid-item>
                  <n-grid-item span="2">
                    <n-form-item label="社交链接" path="social_link">
                      <n-input
                        v-model:value="formData.social_link"
                        type="url"
                        placeholder="可选，例如：https://github.com/owner…"
                        :input-props="{
                          name: 'plugin-social-link',
                          autocomplete: 'off',
                          inputmode: 'url',
                          spellcheck: 'false',
                        }"
                      />
                    </n-form-item>
                  </n-grid-item>
                  <n-grid-item span="2">
                    <n-form-item label="标签" path="tags">
                      <n-dynamic-tags v-model:value="formData.tags" :max="maxPluginTags" />
                    </n-form-item>
                  </n-grid-item>
                  <n-grid-item v-if="!isLocalMode" span="2">
                    <n-form-item label="社区源 CDN">
                      <section class="cdn-panel cdn-options" aria-label="社区源 CDN 设置">
                        <div class="cdn-controls">
                          <div class="cdn-switch-item">
                            <span id="submit-cdn-label" class="cdn-label">社区源 CDN</span>
                            <n-switch
                              v-model:value="formData.cdn_enabled"
                              aria-labelledby="submit-cdn-label"
                              aria-describedby="submit-cdn-state"
                              :disabled="submitting"
                            />
                            <span
                              id="submit-cdn-state"
                              class="cdn-state"
                              :class="formData.cdn_enabled ? 'cdn-state--on' : 'cdn-state--off'"
                            >
                              {{ formData.cdn_enabled ? "已开启" : "已关闭" }}
                            </span>
                          </div>
                          <div
                            v-if="isAdminUser && !selectedDelegatedGrant && formData.cdn_enabled"
                            class="cdn-switch-item"
                          >
                            <span id="submit-cdn-wl-label" class="cdn-label">管理员白名单直发</span>
                            <n-switch
                              v-model:value="formData.cdn_whitelist"
                              class="cdn-whitelist-switch"
                              aria-labelledby="submit-cdn-wl-label"
                              aria-describedby="submit-cdn-wl-state"
                              :disabled="submitting"
                            />
                            <span
                              id="submit-cdn-wl-state"
                              class="cdn-state"
                              :class="
                                formData.cdn_whitelist ? 'cdn-state--whitelist' : 'cdn-state--off'
                              "
                            >
                              {{ formData.cdn_whitelist ? "已开启" : "已关闭" }}
                            </span>
                          </div>
                        </div>
                        <p class="cdn-note">
                          <template
                            v-if="
                              isAdminUser &&
                              !selectedDelegatedGrant &&
                              formData.cdn_enabled &&
                              formData.cdn_whitelist
                            "
                          >
                            仅限管理员自有插件。符合条件的新包直接排队发布，发布时验证插件包、版本和仓库权限。
                          </template>
                          <template v-else-if="formData.cdn_enabled">
                            开启 CDN 后自动跟踪新版本，每个版本会创建制品并按当前站点的{{
                              reviewModeLabel
                            }}处理。通过前仍可通过原 Git 仓库安装。
                          </template>
                          <template v-else>
                            普通 Git 不创建制品，不走外部包扫描。{{ gitSubmissionReviewText }}
                          </template>
                        </p>
                      </section>
                    </n-form-item>
                  </n-grid-item>
                </n-grid>
              </n-form>
            </NTabPane>
            <NTabPane name="zip" tab="上传 ZIP 发布">
              <n-alert v-if="!currentUser" type="warning" :bordered="false" class="mode-alert">
                <template v-if="isLocalMode && !hasEnabledOAuthLogin">
                  当前为本地自用模式，请先登录管理员账号后上传 ZIP 插件包。
                  <n-button text tag="a" href="/admin" type="primary">管理员登录</n-button>
                </template>
                <template v-else>
                  请先登录后上传 ZIP 插件包。
                  <n-button text type="primary" @click="showAuth = true">登录</n-button>
                </template>
              </n-alert>
              <n-alert v-else-if="submissionBlock" type="warning" :bordered="false">{{
                submissionBlock
              }}</n-alert>
              <n-alert
                v-else-if="!canSubmitZip"
                type="warning"
                :bordered="false"
                class="mode-alert"
              >
                <template v-if="!currentUser.email_verified">
                  ZIP 发布需要先验证邮箱，<router-link to="/settings/personal"
                    >前往设置验证邮箱</router-link
                  >。
                </template>
                <template v-else>当前账号暂时没有 ZIP 发布权限，请联系管理员。</template>
              </n-alert>
              <template v-else>
                <n-radio-group
                  v-model:value="zipAction"
                  :disabled="submitting"
                  aria-label="ZIP 发布方式"
                >
                  <n-radio-button value="create">首次发布新插件</n-radio-button>
                  <n-radio-button value="update">更新已有纯 ZIP 插件</n-radio-button>
                </n-radio-group>
                <template v-if="zipAction === 'update'">
                  <n-select
                    v-model:value="zipTargetId"
                    :options="zipOptions"
                    :loading="loadingZipTargets"
                    :disabled="submitting"
                    filterable
                    placeholder="选择要更新的纯 ZIP 插件"
                  />
                  <n-alert v-if="zipTargetsError" type="error">{{ zipTargetsError }}</n-alert>
                  <p v-else-if="!loadingZipTargets && !zipOptions.length">
                    暂无自有或协管的纯 ZIP 插件。
                  </p>
                </template>
                <template v-else>
                  <n-form-item label="站点分类（可选）">
                    <n-select
                      v-model:value="zipCategory"
                      :options="zipCategoryOptions"
                      clearable
                      placeholder="沿用 ZIP metadata.yaml 中的分类"
                      :disabled="submitting"
                    />
                  </n-form-item>
                  <p>
                    不选时使用包内 metadata.yaml
                    的分类；选择后，如果包内未指定分类，首次发布会保留所选站点分类。
                  </p>
                </template>
                <ZipPackageUploadCard
                  v-if="zipAction === 'create' || zipTarget"
                  :key="JSON.stringify([currentUser.id, zipAction, zipTarget?.id])"
                  :mode="zipTarget ? 'upload-artifact' : 'create-zip'"
                  :plugin-id="zipTarget ? String(zipTarget.id) : undefined"
                  :expected-name="zipTarget?.name"
                  :expected-author="zipTarget?.author"
                  hosting-mode="zip"
                  :max-plugin-tags="maxPluginTags"
                  :submitting="submitting"
                  :server-precheck="precheckZipForSubmission"
                  :server-error="zipSubmitError"
                  @reset-idempotency-key="resetZipIdempotencyKey"
                  @submit="handleZipSubmit"
                />
                <n-card v-if="zipSubmission" class="zip-submission-result" size="small">
                  <n-alert type="success" :bordered="false">
                    ZIP 插件提交成功，后续按当前审查模式处理。
                  </n-alert>
                  <div class="zip-submission-links">
                    <router-link :to="zipAuthorPath">查看我的插件</router-link>
                    <router-link
                      :to="{ path: '/plugin-workbench', query: { artifact: zipSubmission.id } }"
                    >
                      打开制品工作台
                    </router-link>
                  </div>
                </n-card>
              </template>
            </NTabPane>
          </NTabs>

          <template v-if="activeMode === 'git'" #footer>
            <div class="form-actions">
              <n-button quaternary @click="goBack">取消</n-button>
              <n-button
                type="primary"
                :loading="submitting"
                :disabled="
                  !currentUser ||
                  (!isLocalAdminDirectSubmit && !selectedRepositoryId) ||
                  (isLocalAdminDirectSubmit && !formData.repo.trim()) ||
                  metadataLoading ||
                  repositoriesLoading ||
                  (!isLocalAdminDirectSubmit && needsOAuthBinding) ||
                  (!isLocalAdminDirectSubmit && needsProviderConnection) ||
                  !siteConfig.market.submissions_enabled
                "
                @click="handleSubmit"
              >
                {{
                  formData.cdn_enabled
                    ? isAdminUser && !selectedDelegatedGrant && formData.cdn_whitelist
                      ? "白名单直发 CDN"
                      : reviewMode === "off"
                        ? "提交并发布 CDN"
                        : "提交 CDN"
                    : gitAutoPublish
                      ? "提交并上架"
                      : "提交审核"
                }}
              </n-button>
            </div>
          </template>
        </n-card>
      </section>
    </main>

    <AuthModal v-if="showAuth" v-model:show="showAuth" destination="/submit?mode=zip" />
    <n-modal
      v-if="activeMode === 'git'"
      v-model:show="showBatchImportModal"
      preset="card"
      title="一键导入已有 GitHub 插件"
      class="batch-import-modal"
      :mask-closable="!batchRunning"
      :closable="!batchRunning"
      :style="{ maxWidth: '680px', width: '92vw' }"
    >
      <div class="batch-import-body">
        <p class="batch-import-intro">
          仅列出当前 GitHub 账号下尚未提交的非 Fork
          源仓库。可勾选单个或多个仓库批量读取元数据并提交，也可单选后填入当前表单再调整。
        </p>

        <div class="batch-import-toolbar">
          <div class="batch-import-toolbar-left">
            <n-button
              size="small"
              secondary
              :disabled="batchRunning || !unsubmittedGithubSourceRepos.length"
              @click="selectAllBatchRepos"
              >全选</n-button
            >
            <n-button
              size="small"
              quaternary
              :disabled="batchRunning || !batchSelectedIds.length"
              @click="clearBatchRepoSelection"
              >清空</n-button
            >
            <n-button
              v-if="nextRepositoryPage"
              size="small"
              tertiary
              :loading="repositoriesLoading"
              :disabled="batchRunning"
              @click="loadRepositories(true)"
              >加载更多仓库</n-button
            >
          </div>
          <span class="batch-import-count">
            已选 {{ batchSelectedIds.length }} / {{ unsubmittedGithubSourceRepos.length }} 个仓库
          </span>
        </div>

        <div v-if="unsubmittedGithubSourceRepos.length" class="batch-repo-list">
          <div
            v-for="repo in unsubmittedGithubSourceRepos"
            :key="repo.id"
            class="batch-repo-item"
            :class="{ 'is-selected': batchSelectedIds.includes(repo.id) }"
          >
            <n-checkbox
              :checked="batchSelectedIds.includes(repo.id)"
              :disabled="batchRunning"
              @update:checked="(checked) => toggleBatchRepoSelection(repo.id, checked)"
            />
            <div class="batch-repo-info">
              <div class="batch-repo-head">
                <span class="batch-repo-name">{{ repo.full_name }}</span>
                <n-tag v-if="repo.owner_type === 'Organization'" size="small" :bordered="false">
                  组织
                </n-tag>
                <n-tag
                  v-if="repo.auth_source === 'github_app'"
                  size="small"
                  type="info"
                  :bordered="false"
                >
                  GitHub App
                </n-tag>
                <n-tag
                  v-if="batchStates[repo.id]?.status === 'ready'"
                  size="small"
                  type="info"
                  :bordered="false"
                >
                  已读取
                </n-tag>
                <n-tag
                  v-else-if="batchStates[repo.id]?.status === 'submitted'"
                  size="small"
                  type="success"
                  :bordered="false"
                >
                  {{ batchStates[repo.id]?.message || "已提交" }}
                </n-tag>
                <n-tag
                  v-else-if="batchStates[repo.id]?.status === 'error'"
                  size="small"
                  type="error"
                  :bordered="false"
                >
                  失败
                </n-tag>
                <n-tag
                  v-else-if="batchStates[repo.id]?.status === 'loading'"
                  size="small"
                  type="warning"
                  :bordered="false"
                >
                  处理中…
                </n-tag>
              </div>
              <p v-if="batchStates[repo.id]?.preview" class="batch-repo-preview">
                {{
                  batchStates[repo.id]?.preview?.display_name ||
                  batchStates[repo.id]?.preview?.name ||
                  repo.name
                }}
                <template v-if="batchStates[repo.id]?.preview?.desc">
                  · {{ batchStates[repo.id]?.preview?.desc }}
                </template>
              </p>
              <p v-else-if="repo.description" class="batch-repo-desc">{{ repo.description }}</p>
              <p
                v-if="batchStates[repo.id]?.status === 'error' && batchStates[repo.id]?.message"
                class="batch-repo-error"
                role="alert"
              >
                {{ batchStates[repo.id]?.message }}
              </p>
            </div>
          </div>
        </div>
        <p v-else class="repository-hint">当前已加载的 GitHub 源仓库均已提交。</p>

        <section
          v-if="!isLocalMode"
          class="batch-import-options cdn-panel cdn-options"
          aria-label="批量导入 CDN 设置"
        >
          <div class="cdn-controls">
            <div class="cdn-switch-item">
              <span id="batch-cdn-label" class="cdn-label">本次导入使用社区源 CDN</span>
              <n-switch
                v-model:value="batchCdnEnabled"
                aria-labelledby="batch-cdn-label"
                aria-describedby="batch-cdn-state"
                :disabled="batchRunning"
              />
              <span
                id="batch-cdn-state"
                class="cdn-state"
                :class="batchCdnEnabled ? 'cdn-state--on' : 'cdn-state--off'"
              >
                {{ batchCdnEnabled ? "已开启" : "已关闭" }}
              </span>
            </div>
            <div v-if="isAdminUser && batchCdnEnabled" class="cdn-switch-item">
              <span id="batch-cdn-wl-label" class="cdn-label">管理员白名单直发</span>
              <n-switch
                v-model:value="batchCdnWhitelist"
                aria-labelledby="batch-cdn-wl-label"
                aria-describedby="batch-cdn-wl-state"
                :disabled="batchRunning"
              />
              <span
                id="batch-cdn-wl-state"
                class="cdn-state"
                :class="batchCdnWhitelist ? 'cdn-state--whitelist' : 'cdn-state--off'"
              >
                {{ batchCdnWhitelist ? "已开启" : "已关闭" }}
              </span>
            </div>
          </div>
          <p class="cdn-note">
            <template v-if="batchCdnEnabled">
              {{
                isAdminUser && batchCdnWhitelist
                  ? "符合白名单条件的新包在发布时验证。"
                  : `新版本会创建制品并按当前站点的${reviewModeLabel}处理，通过后提供 CDN 下载。`
              }}
            </template>
            <template v-else
              >普通 Git 不创建制品，不走外部包扫描。{{ gitSubmissionReviewText }}</template
            >
          </p>
        </section>
      </div>

      <template #footer>
        <div class="batch-import-footer">
          <n-button quaternary :disabled="batchRunning" @click="showBatchImportModal = false">
            关闭
          </n-button>
          <n-space :size="8">
            <n-button
              v-if="batchSelectedIds.length === 1"
              secondary
              :disabled="batchRunning"
              @click="fillSingleRepoToForm"
            >
              填入当前表单
            </n-button>
            <n-button
              secondary
              :loading="batchPreviewing"
              :disabled="batchRunning || !batchSelectedIds.length"
              @click="previewSelectedBatchRepos"
            >
              读取元数据
            </n-button>
            <n-button
              type="primary"
              :loading="batchSubmitting"
              :disabled="
                batchRunning || !batchSelectedIds.length || !siteConfig.market.submissions_enabled
              "
              @click="submitSelectedBatchRepos"
            >
              一键导入并提交（{{ batchSelectedIds.length }}）
            </n-button>
          </n-space>
        </div>
      </template>
    </n-modal>
  </div>
</template>

<script setup lang="ts">
import { computed, h, onMounted, onUnmounted, reactive, ref, shallowRef, watch } from "vue";
import { storeToRefs } from "pinia";
import { useRoute, useRouter } from "vue-router";
import { useSeo, useSeoContext } from "../composables/useSeo";
import {
  NButton,
  NAlert,
  NCheckbox,
  NCard,
  NDropdown,
  NDynamicTags,
  NForm,
  NFormItem,
  NGrid,
  NGridItem,
  NIcon,
  NInput,
  NInputGroup,
  NLayoutHeader,
  NModal,
  NSelect,
  NRadioButton,
  NRadioGroup,
  NTabPane,
  NTabs,
  NSpace,
  NSwitch,
  NTag,
  useMessage,
  type FormInst,
} from "naive-ui";
import { ArrowBack, ChevronDownOutline } from "@vicons/ionicons5";
import { PLUGIN_CATEGORY_OPTIONS, usePluginStore } from "@/stores/plugins";
import ZipPackageUploadCard from "@/components/zip/ZipPackageUploadCard.vue";
import AuthModal from "@/components/AuthModal.vue";
import { generateIdempotencyUuid, useArtifactStore } from "@/stores/artifacts";
import type { PluginArtifact } from "@/schemas/artifacts";
import { submissionBlockReason } from "@/utils/submissionAccess";
import { useAuthStore } from "@/stores/auth";
import { useSiteStore } from "@/stores/site";
import { resolveMaxPluginTags } from "@/schemas/site";
import GitProviderIcon from "@/components/GitProviderIcon.vue";
import ThemeModeButton from "@/components/ThemeModeButton.vue";
import { REVIEW_MODE_LABELS, resolveReviewMode } from "@/utils/reviewMode";
import { useGithubAppCallback } from "@/composables/useGithubAppCallback";
import { getGitProviderLabel, isGithubRepoUrl, isSupportedGitRepoUrl } from "@/utils/github";
import type {
  Plugin,
  GithubPluginRepository,
  OAuthProviderKey,
  PluginManagementGrant,
  PluginSubmissionMetadataPreview,
} from "@/types";

const PLUGIN_NAME_PATTERN = /^astrbot_plugin_[a-z0-9][a-z0-9_]{0,95}$/i;
const router = useRouter();
const route = useRoute();
type SubmitMode = "git" | "zip";

function normalizeSubmitMode(value: unknown): SubmitMode {
  return value === "zip" ? "zip" : "git";
}

const activeMode = shallowRef<SubmitMode>(normalizeSubmitMode(route.query.mode));

watch(
  () => route.query.mode,
  (value) => {
    const nextMode = normalizeSubmitMode(value);
    if (activeMode.value !== nextMode) activeMode.value = nextMode;
  },
  { immediate: true },
);

watch(activeMode, (mode) => {
  if (String(route.query.mode || "") === mode) return;
  void router.replace({ query: { ...route.query, mode } });
});
const goBack = () => router.back();
const { brandName } = useSeoContext();
useSeo({
  title: "提交插件",
  description: computed(() => `向 ${brandName.value} 提交 AstrBot 社区插件。`),
  path: "/submit",
});
const message = useMessage();
const store = usePluginStore();
const siteStore = useSiteStore();
const authStore = useAuthStore();
const { handleGithubAppCallback } = useGithubAppCallback();
const { currentUser } = storeToRefs(authStore);
const { siteConfig } = storeToRefs(siteStore);
const reviewMode = computed(() => resolveReviewMode(siteConfig.value.market));
const reviewModeLabel = computed(() => REVIEW_MODE_LABELS[reviewMode.value]);
const gitAutoPublish = computed(
  () => reviewMode.value === "off" || Boolean(siteConfig.value.market.plugin_auto_approve_enabled),
);

const gitSubmissionReviewText = computed(() =>
  gitAutoPublish.value ? "基础检查通过后直接上架。" : "提交后进入人工审核队列。",
);
const githubAppAvailable = computed(() =>
  Boolean(
    siteConfig.value.auth?.github_app_enabled && siteConfig.value.auth?.github_app_configured,
  ),
);
const isAdminUser = computed(
  () => currentUser.value?.role === "core_admin" || currentUser.value?.role === "admin",
);
const isLocalMode = computed(() => siteConfig.value.storage_mode === "local");
const isLocalAdminDirectSubmit = computed(() => isLocalMode.value && isAdminUser.value);
const showAuth = shallowRef(false);
const artifactStore = useArtifactStore();
const submitting = shallowRef(false);
const submissionBlock = computed(() =>
  submissionBlockReason(currentUser.value, siteConfig.value.market?.submissions_enabled),
);
const zipSubmission = shallowRef<PluginArtifact | null>(null);
const zipSubmitError = shallowRef<unknown>(null);
const zipCategory = shallowRef<string | null>(null);
const zipIdempotencyKey = shallowRef(generateIdempotencyUuid());
const zipAction = shallowRef<"create" | "update">("create");
const zipTargetId = shallowRef<string | null>(null);
const zipTargets = shallowRef<Plugin[]>([]);
const loadingZipTargets = shallowRef(false);
const zipTargetsError = shallowRef("");
const zipOptions = computed(() =>
  zipTargets.value.map((plugin) => ({
    label: `${plugin.display_name || plugin.name} · ${plugin.author} (#${plugin.id})`,
    value: String(plugin.id),
  })),
);
const zipTarget = computed(() =>
  zipAction.value === "update"
    ? zipTargets.value.find((plugin) => String(plugin.id) === zipTargetId.value)
    : undefined,
);
const isDeveloper = computed(() => Boolean(currentUser.value?.is_developer));
const canSubmitGit = computed(() => {
  if (!currentUser.value) return false;
  if (typeof currentUser.value.can_submit_plugin === "boolean") {
    return currentUser.value.can_submit_plugin;
  }
  return (
    isLocalAdminDirectSubmit.value ||
    isAdminUser.value ||
    isDeveloper.value ||
    hasOwnPersonalAuth.value ||
    Boolean(currentUser.value.github_login || currentUser.value.oauth_identities?.length)
  );
});
const canSubmitZip = computed(() => {
  if (!currentUser.value || submissionBlock.value) return false;
  if (typeof currentUser.value.can_submit_zip_plugin === "boolean") {
    return currentUser.value.can_submit_zip_plugin;
  }
  return isAdminUser.value || isDeveloper.value || Boolean(currentUser.value.email_verified);
});
const zipAuthorPath = computed(() => {
  const username =
    currentUser.value?.public_username ||
    currentUser.value?.github_login ||
    currentUser.value?.username;
  return username ? `/author/${encodeURIComponent(username)}` : "/settings/personal";
});
const zipCategoryOptions = PLUGIN_CATEGORY_OPTIONS;

let submitSeq = 0;
let zipPending = false;
function resetZipIdempotencyKey(): void {
  submitSeq++;
  if (zipPending) {
    submitting.value = false;
    zipPending = false;
  }
  zipIdempotencyKey.value = generateIdempotencyUuid();
  zipSubmitError.value = null;
  zipSubmission.value = null;
}

watch([zipCategory, zipTargetId, zipAction, activeMode, canSubmitZip], resetZipIdempotencyKey, {
  flush: "sync",
});
watch(
  () => currentUser.value?.id,
  () => {
    resetZipIdempotencyKey();
    zipCategory.value = null;
    zipTargetId.value = null;
    zipAction.value = "create";
    showAuth.value = false;
  },
  { flush: "sync" },
);

const canLoadZipTargets = computed(
  () =>
    activeMode.value === "zip" &&
    canSubmitZip.value &&
    (isDeveloper.value || isAdminUser.value || Boolean(currentUser.value?.has_delegated_plugins)),
);
watch(
  [() => currentUser.value?.id, canLoadZipTargets],
  async ([, allowed], _, onCleanup) => {
    let stale = false;
    onCleanup(() => {
      stale = true;
    });
    zipTargets.value = [];
    zipTargetsError.value = "";
    loadingZipTargets.value = allowed;
    if (!allowed) return;
    try {
      const { items, delegated_items } = await store.loadMyPluginPortfolio();
      if (!stale)
        zipTargets.value = [...items, ...delegated_items].filter(
          (plugin) => plugin.hosting_mode === "zip",
        );
    } catch (error) {
      if (!stale) zipTargetsError.value = errorMessage(error, "加载纯 ZIP 插件失败");
    } finally {
      if (!stale) loadingZipTargets.value = false;
    }
  },
  { immediate: true },
);

async function handleZipSubmit(file: File): Promise<void> {
  if (
    activeMode.value !== "zip" ||
    !currentUser.value ||
    !canSubmitZip.value ||
    submitting.value ||
    zipSubmission.value
  )
    return;
  const pluginId = zipTarget.value && String(zipTarget.value.id);
  if (zipAction.value === "update" && !pluginId) return;
  const snapshot = {
    file,
    pluginId,
    userId: currentUser.value.id,
    seq: ++submitSeq,
    category: zipCategory.value || undefined,
    idempotencyKey: zipIdempotencyKey.value,
  } as const;
  const isCurrent = () => snapshot.seq === submitSeq && currentUser.value?.id === snapshot.userId;
  zipSubmitError.value = null;
  try {
    submitting.value = true;
    zipPending = true;
    const artifact = snapshot.pluginId
      ? await artifactStore.submitUpload(snapshot.pluginId, snapshot.file)
      : (
          await store.submitZipPlugin({
            file: snapshot.file,
            category: snapshot.category,
            idempotencyKey: snapshot.idempotencyKey,
          })
        ).artifact;
    if (!isCurrent()) return;
    zipSubmission.value = artifact;
    message.success("ZIP 插件提交成功，后续按当前审查模式处理");
    if (!snapshot.pluginId) await authStore.loadCurrentUser({ force: true });
  } catch (error) {
    if (!isCurrent()) return;
    if (zipSubmission.value) {
      message.warning(errorMessage(error, "插件已提交，但刷新账号信息失败"));
      return;
    }
    zipSubmitError.value = error;
    message.error(errorMessage(error, "ZIP 提交失败"));
  } finally {
    if (isCurrent()) {
      submitting.value = false;
      zipPending = false;
    }
  }
}

async function precheckZipForSubmission(file: File) {
  if (zipTarget.value) return store.precheckZipPackage(file, String(zipTarget.value.id));
  return store.precheckZipPackage(file);
}
const delegatedSubmissionGrants = shallowRef<PluginManagementGrant[]>([]);
const selectedOwnerKey = shallowRef("self");
const delegatedHasAppInstallations = shallowRef(false);
const delegatedReposLoaded = shallowRef(false);
const hasOwnPersonalAuth = computed(() =>
  Boolean(currentUser.value?.has_oauth_binding || currentUser.value?.has_github_app_installation),
);
const hasOwnSubmissionPermission = computed(
  () => isLocalAdminDirectSubmit.value || hasOwnPersonalAuth.value,
);
const ownerScopeOptions = computed(() => [
  ...(hasOwnSubmissionPermission.value ? [{ label: "我自己", value: "self" }] : []),
  ...delegatedSubmissionGrants.value.map((grant) => ({
    label: `代主号提交：@${grant.owner_username}（全部插件授权）`,
    value: `grant:${grant.id}`,
  })),
]);
const selectedDelegatedGrant = computed<PluginManagementGrant | null>(() => {
  if (!selectedOwnerKey.value.startsWith("grant:")) return null;
  const grantId = selectedOwnerKey.value.slice(6);
  return delegatedSubmissionGrants.value.find((grant) => grant.id === grantId) ?? null;
});
const enabledOAuthProviders = computed(() => {
  const configured = siteConfig.value.auth.oauth_providers;
  if (Array.isArray(configured) && configured.length > 0) {
    return configured.filter((item) => item.enabled);
  }
  const fallback: Array<{ provider: OAuthProviderKey; enabled: boolean }> = [
    { provider: "github", enabled: Boolean(siteConfig.value.auth.github_login_enabled) },
    { provider: "gitlab", enabled: Boolean(siteConfig.value.auth.gitlab_login_enabled) },
    { provider: "gitee", enabled: Boolean(siteConfig.value.auth.gitee_login_enabled) },
    { provider: "atomgit", enabled: Boolean(siteConfig.value.auth.atomgit_login_enabled) },
    { provider: "gitea", enabled: Boolean(siteConfig.value.auth.gitea_login_enabled) },
  ];
  return fallback
    .filter((item) => item.enabled)
    .map((item) => ({
      provider: item.provider,
      label: getGitProviderLabel(item.provider),
      enabled: true,
      login_path:
        item.provider === "github"
          ? "/v1/auth/github/login"
          : `/v1/auth/oauth/${item.provider}/login`,
    }));
});
const hasEnabledOAuthLogin = computed(() => enabledOAuthProviders.value.length > 0);
const githubProviderOption = {
  provider: "github" as OAuthProviderKey,
  label: "GitHub",
  enabled: true,
  login_path: "/v1/auth/github/login",
};
const availableProviders = computed(() => {
  const providers = [...enabledOAuthProviders.value];
  if (
    (githubAppAvailable.value || currentUser.value?.has_github_app_installation) &&
    !providers.some((item) => item.provider === "github")
  ) {
    providers.unshift(githubProviderOption);
  }
  return providers.length > 0 ? providers : [githubProviderOption];
});
const selectedProvider = shallowRef<OAuthProviderKey>("github");
const selectedProviderLabel = computed(() => getGitProviderLabel(selectedProvider.value));
const selectedProviderOAuthEnabled = computed(() =>
  enabledOAuthProviders.value.some((item) => item.provider === selectedProvider.value),
);
const githubAppOnlyConnection = computed(
  () =>
    selectedProvider.value === "github" &&
    githubAppAvailable.value &&
    !selectedProviderOAuthEnabled.value,
);
const showConnectProviderButton = computed(
  () =>
    selectedProvider.value !== "github" ||
    selectedProviderOAuthEnabled.value ||
    !githubAppAvailable.value,
);
const boundProviders = computed(
  () => new Set((currentUser.value?.oauth_identities || []).map((item) => item.provider)),
);
const providerDropdownOptions = computed(() =>
  availableProviders.value.map((item) => {
    const isBound =
      boundProviders.value.has(item.provider) ||
      (item.provider === "github" &&
        Boolean(currentUser.value?.github_login || currentUser.value?.has_github_app_installation));
    const statusSuffix = currentUser.value ? (isBound ? " · 已绑定" : " · 未绑定") : "";
    return {
      key: item.provider,
      label: `${item.label}${statusSuffix}`,
      icon: () => h(GitProviderIcon, { provider: item.provider, size: 16 }),
    };
  }),
);
function handleSelectProvider(key: string | number): void {
  const provider = String(key) as OAuthProviderKey;
  if (availableProviders.value.some((item) => item.provider === provider)) {
    switchProvider(provider);
  }
}
const showNonGithubDirectCloneHint = computed(() => {
  if (formData.cdn_enabled) return false;
  const repo = formData.repo.trim();
  if (repo) return isSupportedGitRepoUrl(repo) && !isGithubRepoUrl(repo);
  return !isLocalAdminDirectSubmit.value && selectedProvider.value !== "github";
});

function connectProvider(provider: OAuthProviderKey): void {
  if (provider === "github") {
    authStore.loginWithGithub("/submit");
    return;
  }
  authStore.loginWithOAuth(provider, "/submit");
}
const connectSelectedProvider = () => connectProvider(selectedProvider.value);
const installGithubApp = () => store.installGithubApp("/submit");

const formRef = ref<FormInst | null>(null);
const metadataLoading = shallowRef(false);
const lastPreviewRepo = shallowRef("");
const maxPluginTags = computed(() => resolveMaxPluginTags(siteConfig.value.market));
const pluginCategoryOptions = PLUGIN_CATEGORY_OPTIONS;

type SubmissionFormData = {
  cdn_enabled: boolean;
  cdn_whitelist: boolean;
  repository_id: string;
  name: string;
  display_name: string;
  desc: string;
  short_desc: string;
  author: string;
  repo: string;
  category: string;
  tags: string[];
  social_link: string;
};

type TextAutofillField = Exclude<
  keyof SubmissionFormData,
  "repo" | "repository_id" | "tags" | "cdn_enabled" | "cdn_whitelist"
>;

const metadataStatus = reactive({
  type: "" as "" | "success" | "warning" | "error",
  text: "",
});

const formData = reactive<SubmissionFormData>({
  cdn_enabled: false,
  cdn_whitelist: false,
  repository_id: "",
  name: "",
  display_name: "",
  desc: "",
  short_desc: "",
  author: "",
  repo: "",
  category: "",
  tags: [],
  social_link: "",
});

watch(
  () => formData.cdn_enabled,
  (enabled) => {
    if (!enabled) formData.cdn_whitelist = false;
  },
);

const autoFilledTextValues = reactive<Partial<Record<TextAutofillField, string>>>({});
const autoFilledTags = shallowRef<string[]>([]);

const repositories = shallowRef<GithubPluginRepository[]>([]);
const repositoriesLoading = shallowRef(false);
const repositoriesRefreshing = shallowRef(false);
const repositoryMenuOpen = shallowRef(false);
const repositoriesError = shallowRef("");
const needsProviderConnection = shallowRef(false);
const oauthBindingBlocked = shallowRef(false);
const needsOAuthBinding = computed(() => {
  if (!currentUser.value || isLocalAdminDirectSubmit.value) return false;
  if (selectedDelegatedGrant.value) {
    return (
      (delegatedReposLoaded.value &&
        !delegatedHasAppInstallations.value &&
        !currentUser.value.has_oauth_binding) ||
      oauthBindingBlocked.value
    );
  }
  return (
    (currentUser.value.has_oauth_binding === false &&
      !currentUser.value.has_github_app_installation) ||
    oauthBindingBlocked.value
  );
});
const restrictedOrganizations = shallowRef<string[]>([]);
const nextRepositoryPage = shallowRef<number | null>(null);
const selectedRepositoryId = shallowRef<string | null>(null);
const unsubmittedGithubSourceRepos = computed(() =>
  selectedProvider.value === "github"
    ? repositories.value.filter((repo) => !repo.fork && !repo.submitted)
    : [],
);
const showGithubOneClickImport = computed(
  () =>
    Boolean(currentUser.value) &&
    !isLocalAdminDirectSubmit.value &&
    !selectedDelegatedGrant.value &&
    selectedProvider.value === "github" &&
    !needsOAuthBinding.value &&
    !needsProviderConnection.value &&
    (unsubmittedGithubSourceRepos.value.length > 0 || Boolean(nextRepositoryPage.value)),
);
const repositoryOptions = computed(() =>
  repositories.value.map((repo) => ({
    label: `${repo.full_name}${repo.auth_source === "github_app" ? (selectedDelegatedGrant.value ? " · [主号 GitHub App]" : " · [GitHub App]") : ""}${repo.owner_type === "Organization" ? " · 组织" : ""}${repo.fork ? " · Fork" : ""}${repo.submitted ? " · 已提交" : ""}`,
    value: repo.id,
    disabled: !!repo.submitted,
  })),
);

type BatchRepoState = {
  status: "idle" | "loading" | "ready" | "submitted" | "error";
  preview?: PluginSubmissionMetadataPreview;
  message?: string;
};
const showBatchImportModal = shallowRef(false);
const batchSelectedIds = ref<string[]>([]);
const batchStates = reactive<Record<string, BatchRepoState>>({});
const batchCdnEnabled = shallowRef(false);
const batchCdnWhitelist = shallowRef(false);
const batchPreviewing = shallowRef(false);
const batchSubmitting = shallowRef(false);
const batchRunning = computed(() => batchPreviewing.value || batchSubmitting.value);

watch(batchCdnEnabled, (enabled) => {
  if (!enabled) batchCdnWhitelist.value = false;
});
watch(unsubmittedGithubSourceRepos, (repos) => {
  const validIds = new Set(repos.map((repo) => repo.id));
  batchSelectedIds.value = batchSelectedIds.value.filter((id) => validIds.has(id));
});

let repositoryRequestId = 0;
let lastRepositoryRefreshAt = 0;
let repositoryRefreshTimer: number | undefined;
onMounted(() => {
  void authStore.loadCurrentUser().then(async () => {
    const previousOwnerKey = selectedOwnerKey.value;
    await loadDelegatedSubmissionGrants();
    if (selectedOwnerKey.value !== previousOwnerKey || selectedDelegatedGrant.value) {
      await loadRepositories(false);
    }
    await handleGithubAppCallback(async () => {
      await authStore.loadCurrentUser({ force: true });
      await loadDelegatedSubmissionGrants();
      await loadRepositories(false);
    });
  });
  window.addEventListener("focus", refreshRepositoriesAutomatically);
  window.addEventListener("online", refreshRepositoriesAutomatically);
  document.addEventListener("visibilitychange", refreshRepositoriesAutomatically);
  repositoryRefreshTimer = window.setInterval(refreshRepositoriesAutomatically, 60_000);
});
onUnmounted(() => {
  submitSeq++;
  repositoryRequestId++;
  metadataRequestId++;
  window.removeEventListener("focus", refreshRepositoriesAutomatically);
  window.removeEventListener("online", refreshRepositoriesAutomatically);
  document.removeEventListener("visibilitychange", refreshRepositoriesAutomatically);
  window.clearInterval(repositoryRefreshTimer);
});

function resetRepositorySelection(): void {
  selectedRepositoryId.value = null;
  repositories.value = [];
  nextRepositoryPage.value = null;
  showBatchImportModal.value = false;
  batchSelectedIds.value = [];
  formData.repo = "";
  formData.repository_id = "";
  formData.name = "";
  formData.display_name = "";
  formData.desc = "";
  formData.social_link = "";
  formData.cdn_whitelist = false;
  restrictedOrganizations.value = [];
  metadataRequestId++;
  metadataLoading.value = false;
  clearMetadataStatus();
}

async function loadDelegatedSubmissionGrants(): Promise<void> {
  if (!currentUser.value) {
    delegatedSubmissionGrants.value = [];
    selectedOwnerKey.value = "self";
    return;
  }
  try {
    const result = await store.loadMyPluginGrants();
    delegatedSubmissionGrants.value = (result?.incoming || []).filter(
      (grant) => grant.status === "active" && grant.scope === "all_future",
    );
  } catch {
    delegatedSubmissionGrants.value = [];
  }
  const previousKey = selectedOwnerKey.value;
  if (!hasOwnSubmissionPermission.value && delegatedSubmissionGrants.value.length > 0) {
    selectedOwnerKey.value = `grant:${delegatedSubmissionGrants.value[0]!.id}`;
  } else if (
    selectedOwnerKey.value !== "self" &&
    !delegatedSubmissionGrants.value.some((grant) => `grant:${grant.id}` === selectedOwnerKey.value)
  ) {
    selectedOwnerKey.value = "self";
  }
  if (selectedOwnerKey.value !== previousKey) {
    delegatedReposLoaded.value = false;
    delegatedHasAppInstallations.value = false;
  }
}

function handleOwnerScopeChange(value: string): void {
  if (selectedOwnerKey.value === value) return;
  selectedOwnerKey.value = value;
  delegatedReposLoaded.value = false;
  delegatedHasAppInstallations.value = false;
  oauthBindingBlocked.value = false;
  if (selectedDelegatedGrant.value) selectedProvider.value = "github";
  resetRepositorySelection();
  void loadRepositories(false);
}

function switchProvider(provider: OAuthProviderKey): void {
  if (selectedProvider.value === provider) return;
  selectedProvider.value = provider;
  resetRepositorySelection();
  void loadRepositories(false);
}

function isProviderAuthErrorCode(code: string | undefined): boolean {
  if (!code) return false;
  return (
    code === "github_authorization_required" ||
    code === "github_authorization_denied" ||
    code.endsWith("_authorization_required") ||
    code.endsWith("_authorization_denied") ||
    code.endsWith("_token_expired")
  );
}

function refreshRepositoriesAutomatically(): void {
  if (
    document.visibilityState === "hidden" ||
    !currentUser.value ||
    needsOAuthBinding.value ||
    needsProviderConnection.value ||
    repositoriesLoading.value ||
    repositoriesRefreshing.value ||
    repositoryMenuOpen.value ||
    metadataLoading.value ||
    submitting.value ||
    Date.now() - lastRepositoryRefreshAt < 45_000
  )
    return;
  void loadRepositories(false, true);
}

function refreshRepositoriesOnOpen(show: boolean): void {
  repositoryMenuOpen.value = show;
  if (!show) refreshRepositoriesAutomatically();
}
watch(
  [
    () => currentUser.value?.id,
    activeMode,
    () => currentUser.value?.has_oauth_binding,
    () => currentUser.value?.has_github_app_installation,
    () => currentUser.value?.oauth_identities,
    githubAppAvailable,
    isLocalAdminDirectSubmit,
  ],
  () => {
    oauthBindingBlocked.value = false;
    const identities = currentUser.value?.oauth_identities || [];
    const allowed = new Set(availableProviders.value.map((item) => item.provider));
    if (identities.length > 0) {
      const boundSelected =
        identities.some((item) => item.provider === selectedProvider.value) ||
        (selectedProvider.value === "github" &&
          Boolean(currentUser.value?.has_github_app_installation));
      if (!boundSelected) {
        const firstBound = identities.find((item) => allowed.has(item.provider));
        if (firstBound) selectedProvider.value = firstBound.provider;
      }
    } else if (!allowed.has(selectedProvider.value) && availableProviders.value[0]) {
      selectedProvider.value = availableProviders.value[0].provider;
    }
    void loadRepositories(false);
  },
  { immediate: true },
);

async function loadRepositories(append: boolean, silent = false): Promise<void> {
  const requestId = ++repositoryRequestId;
  if (
    activeMode.value !== "git" ||
    !currentUser.value ||
    isLocalAdminDirectSubmit.value ||
    (needsOAuthBinding.value && !selectedDelegatedGrant.value)
  ) {
    repositories.value = [];
    repositoriesLoading.value = false;
    repositoriesRefreshing.value = false;
    needsProviderConnection.value = false;
    restrictedOrganizations.value = [];
    repositoriesError.value = "";
    return;
  }
  repositoriesLoading.value = !silent;
  repositoriesRefreshing.value = silent;
  lastRepositoryRefreshAt = Date.now();
  if (!silent) {
    repositoriesError.value = "";
    needsProviderConnection.value = false;
  }
  let page = append ? nextRepositoryPage.value : 1;
  const found = new Map((append ? repositories.value : []).map((repo) => [repo.id, repo]));
  const restricted = new Set<string>(append ? restrictedOrganizations.value : []);
  const provider = selectedProvider.value;
  try {
    if (selectedDelegatedGrant.value && provider === "github") {
      const grantId = selectedDelegatedGrant.value.id;
      const delegatedResult = await store.loadDelegatedGrantRepositories(grantId);
      if (requestId !== repositoryRequestId) return;
      delegatedHasAppInstallations.value = delegatedResult.has_github_app_installations;
      delegatedReposLoaded.value = true;
      for (const repo of delegatedResult.items) {
        found.set(repo.id, repo);
      }
      if (hasOwnPersonalAuth.value) {
        const ownResult = await store.loadGithubRepositories(1).catch(() => null);
        if (requestId !== repositoryRequestId) return;
        for (const repo of ownResult?.items || []) {
          if (!found.has(repo.id)) found.set(repo.id, repo);
        }
      }
      page = null;
    } else {
      // Keep each interaction bounded while retaining an explicit continuation for large accounts.
      for (let count = 0; page && count < 10; count++) {
        const result =
          provider === "github"
            ? await store.loadGithubRepositories(page)
            : await store.loadProviderRepositories(provider, page);
        if (requestId !== repositoryRequestId) return;
        result.items.forEach((repo) => found.set(repo.id, repo));
        if (provider === "github") {
          (result.restricted_organizations || []).forEach((org) => restricted.add(org));
        }
        page = result.next_page;
      }
    }
    // Passive updates and partial pages must not replace the current selection or draft.
    // Submission and publication still verify current access on the server.
    if ((silent || page) && selectedRepositoryId.value && !found.has(selectedRepositoryId.value)) {
      const selected = repositories.value.find((repo) => repo.id === selectedRepositoryId.value);
      if (selected) found.set(selected.id, selected);
    }
    repositories.value = Array.from(found.values());
    restrictedOrganizations.value = Array.from(restricted);
    repositoriesError.value = "";
    nextRepositoryPage.value = page;
    if (!page && selectedRepositoryId.value && !found.has(selectedRepositoryId.value)) {
      selectedRepositoryId.value = null;
      formData.repo = "";
      formData.repository_id = "";
      formData.social_link = "";
      metadataRequestId++;
      metadataLoading.value = false;
      clearMetadataStatus();
    }
  } catch (error) {
    if (requestId !== repositoryRequestId) return;
    if (selectedDelegatedGrant.value && provider === "github") {
      delegatedReposLoaded.value = true;
    }
    const code = (error as { code?: string }).code;
    if (code === "oauth_binding_required") oauthBindingBlocked.value = true;
    needsProviderConnection.value = isProviderAuthErrorCode(code);
    if (!silent || needsProviderConnection.value || oauthBindingBlocked.value)
      repositoriesError.value = errorMessage(error, "仓库列表加载失败");
  } finally {
    if (requestId === repositoryRequestId) {
      repositoriesLoading.value = false;
      repositoriesRefreshing.value = false;
    }
  }
}

function resetFormForRepository(repo: GithubPluginRepository): void {
  metadataRequestId++;
  selectedRepositoryId.value = repo.id;
  const ownerHandle =
    selectedDelegatedGrant.value?.owner_username ||
    currentUser.value?.public_username ||
    currentUser.value?.github_login ||
    repo.owner;
  const defaultAuthorPage = `${window.location.origin}/author/${encodeURIComponent(ownerHandle)}`;
  Object.assign(formData, {
    cdn_whitelist: false,
    repository_id: repo.id,
    repo: repo.repo,
    name: "",
    display_name: "",
    desc: "",
    short_desc: "",
    author: "",
    social_link: defaultAuthorPage,
    category: "",
    tags: [],
  });
  Object.keys(autoFilledTextValues).forEach(
    (key) => delete autoFilledTextValues[key as TextAutofillField],
  );
  for (const key of [
    "name",
    "display_name",
    "desc",
    "short_desc",
    "author",
    "social_link",
  ] as const) {
    autoFilledTextValues[key] = formData[key];
  }
  autoFilledTags.value = [];
}

async function selectRepository(id: string): Promise<void> {
  const repo = repositories.value.find((item) => item.id === id);
  if (!repo) return;
  resetFormForRepository(repo);
  await fetchMetadataFromRepo();
}

function openBatchImportModal(): void {
  const availableIds = unsubmittedGithubSourceRepos.value.map((repo) => repo.id);
  if (selectedRepositoryId.value && availableIds.includes(selectedRepositoryId.value)) {
    batchSelectedIds.value = [selectedRepositoryId.value];
  } else {
    batchSelectedIds.value = [...availableIds];
  }
  batchCdnEnabled.value = formData.cdn_enabled;
  batchCdnWhitelist.value = false;
  showBatchImportModal.value = true;
}

function selectAllBatchRepos(): void {
  batchSelectedIds.value = unsubmittedGithubSourceRepos.value.map((repo) => repo.id);
}

function clearBatchRepoSelection(): void {
  batchSelectedIds.value = [];
}

function toggleBatchRepoSelection(repoId: string, checked: boolean): void {
  if (checked) {
    if (!batchSelectedIds.value.includes(repoId)) {
      batchSelectedIds.value = [...batchSelectedIds.value, repoId];
    }
    return;
  }
  batchSelectedIds.value = batchSelectedIds.value.filter((id) => id !== repoId);
}

async function fillSingleRepoToForm(): Promise<void> {
  const targetId = batchSelectedIds.value[0];
  if (!targetId) return;
  const repo = repositories.value.find((item) => item.id === targetId);
  if (!repo) return;
  showBatchImportModal.value = false;
  resetFormForRepository(repo);
  await fetchMetadataFromRepo(true);
}

async function previewBatchRepo(
  repo: GithubPluginRepository,
): Promise<PluginSubmissionMetadataPreview | null> {
  batchStates[repo.id] = { status: "loading" };
  try {
    const preview = await store.fetchPluginSubmissionMetadata(repo.repo, repo.id, true);
    batchStates[repo.id] = { status: "ready", preview };
    return preview;
  } catch (error) {
    const code = (error as { code?: string }).code;
    if (code === "oauth_binding_required") oauthBindingBlocked.value = true;
    if (isProviderAuthErrorCode(code)) needsProviderConnection.value = true;
    batchStates[repo.id] = {
      status: "error",
      message: metadataErrorMessage(error),
    };
    return null;
  }
}

async function previewSelectedBatchRepos(): Promise<void> {
  const targets = unsubmittedGithubSourceRepos.value.filter((repo) =>
    batchSelectedIds.value.includes(repo.id),
  );
  if (!targets.length) return;
  batchPreviewing.value = true;
  try {
    for (const repo of targets) {
      await previewBatchRepo(repo);
    }
  } finally {
    batchPreviewing.value = false;
  }
}

async function submitSelectedBatchRepos(): Promise<void> {
  if (batchRunning.value) return;
  if (!siteConfig.value.market?.submissions_enabled) {
    message.warning("当前站点已暂停插件提交");
    return;
  }
  const targets = unsubmittedGithubSourceRepos.value.filter((repo) =>
    batchSelectedIds.value.includes(repo.id),
  );
  if (!targets.length) return;
  batchSubmitting.value = true;
  let succeeded = 0;
  let failed = 0;
  try {
    for (const repo of targets) {
      let preview = batchStates[repo.id]?.preview;
      if (!preview) {
        preview = (await previewBatchRepo(repo)) ?? undefined;
      }
      if (!preview) {
        failed += 1;
        continue;
      }
      const name = cleanText(preview.name);
      const desc = cleanText(preview.desc);
      const author = cleanText(preview.author);
      if (!PLUGIN_NAME_PATTERN.test(name) || !desc || !author) {
        batchStates[repo.id] = {
          status: "error",
          preview,
          message: "元数据缺少合法插件名、简介或作者，可单选后填入表单补充",
        };
        failed += 1;
        continue;
      }
      if (Array.from(desc).length > 120) {
        batchStates[repo.id] = {
          status: "error",
          preview,
          message: "插件简介超过 120 字，请单选后填入表单精简",
        };
        failed += 1;
        continue;
      }
      const ownerHandle =
        currentUser.value?.public_username || currentUser.value?.github_login || repo.owner;
      const defaultAuthorPage = `${window.location.origin}/author/${encodeURIComponent(ownerHandle)}`;
      const rawCategory = cleanText(preview.category);
      const validCategory = pluginCategoryOptions.some((option) => option.value === rawCategory)
        ? rawCategory
        : "";
      const payload: Record<string, unknown> = {
        cdn_enabled: batchCdnEnabled.value,
        repository_id: repo.id,
        name,
        display_name: cleanText(preview.display_name),
        desc,
        short_desc: cleanText(preview.short_desc),
        author,
        repo: repo.repo,
        category: validCategory,
        tags: cleanTags(preview.tags),
        social_link: cleanText(preview.social_link) || defaultAuthorPage,
      };
      if (isAdminUser.value && batchCdnEnabled.value) {
        payload.cdn_whitelist = batchCdnWhitelist.value;
      }
      batchStates[repo.id] = { status: "loading", preview };
      try {
        const result = await store.submitPlugin(payload);
        batchStates[repo.id] = { status: "submitted", preview, message: submissionMessage(result) };
        batchSelectedIds.value = batchSelectedIds.value.filter((id) => id !== repo.id);
        succeeded += 1;
      } catch (error) {
        const code = (error as { code?: string }).code;
        if (code === "oauth_binding_required") oauthBindingBlocked.value = true;
        if (isProviderAuthErrorCode(code)) needsProviderConnection.value = true;
        batchStates[repo.id] = {
          status: "error",
          preview,
          message: errorMessage(error, "提交失败"),
        };
        failed += 1;
      }
    }
  } finally {
    batchSubmitting.value = false;
  }

  if (succeeded > 0) {
    await loadRepositories(false, true);
  }
  if (succeeded > 0 && failed === 0) {
    message.success(`已成功导入并提交 ${succeeded} 个 GitHub 插件`);
  } else if (succeeded > 0 && failed > 0) {
    message.warning(`已提交 ${succeeded} 个插件，另有 ${failed} 个失败，请查看失败原因`);
  } else if (failed > 0) {
    message.error(`${failed} 个插件导入失败，请查看详情`);
  }
}

const metadataFeedbackClass = computed(() => ({
  "metadata-feedback": true,
  "is-success": metadataStatus.type === "success",
  "is-warning": metadataStatus.type === "warning",
  "is-error": metadataStatus.type === "error",
}));

const rules = {
  name: [
    { required: true, message: "请输入插件名", trigger: "blur" },
    {
      pattern: PLUGIN_NAME_PATTERN,
      message: "请以 astrbot_plugin_ 开头，后接 1 至 96 个英文字母、数字或下划线，首位不能是下划线",
      trigger: "blur",
    },
  ],
  desc: [
    { required: true, message: "请输入插件简介", trigger: "blur" },
    {
      validator: (_, value) => Array.from((value || "").toString()).length <= 120,
      message: "插件简介最多 120 字",
      trigger: ["input", "blur"],
    },
  ],
  author: {
    required: true,
    message: "请输入作者显示名",
    trigger: "blur",
  },
  repo: [
    { required: true, message: "请输入受支持平台的 Git 仓库地址", trigger: "blur" },
    {
      validator: (_, value) => isSupportedGitRepoUrl(String(value || "").trim()),
      message: "请输入有效的 GitHub / GitLab / Gitee / AtomGit / Gitea 公开 HTTPS 仓库地址",
      trigger: "blur",
    },
  ],
  tags: [
    {
      validator: (_, value) => !Array.isArray(value) || value.length <= maxPluginTags.value,
      message: () => `标签最多 ${maxPluginTags.value} 个`,
      trigger: ["change", "blur"],
    },
  ],
};

let metadataRequestId = 0;

function cleanText(value: unknown): string {
  return String(value || "").trim();
}

function clearMetadataStatus() {
  metadataStatus.type = "";
  metadataStatus.text = "";
}

function cleanTags(tags: unknown): string[] {
  const rawTags = Array.isArray(tags) ? tags : [];
  return Array.from(new Set(rawTags.map((tag) => cleanText(tag)).filter(Boolean))).slice(
    0,
    maxPluginTags.value,
  );
}

function applyTextField(field: TextAutofillField, value: unknown): boolean {
  const nextValue = cleanText(value);
  if (!nextValue) return false;
  const currentValue = cleanText(formData[field]);
  const previousAutoValue = autoFilledTextValues[field] || "";
  if (currentValue && currentValue !== previousAutoValue) return false;
  if (field === "category" && !pluginCategoryOptions.some((option) => option.value === nextValue)) {
    return false;
  }
  formData[field] = nextValue;
  autoFilledTextValues[field] = formData[field];
  return currentValue !== formData[field];
}

function applyTags(value: unknown): boolean {
  const nextTags = cleanTags(value);
  if (!nextTags.length) return false;
  const currentTags = cleanTags(formData.tags);
  if (currentTags.length && currentTags.join("\n") !== autoFilledTags.value.join("\n")) {
    return false;
  }
  formData.tags = nextTags;
  autoFilledTags.value = [...nextTags];
  return currentTags.join("\n") !== nextTags.join("\n");
}

function applyMetadataPreview(preview: PluginSubmissionMetadataPreview): number {
  let applied = 0;
  const fields: TextAutofillField[] = [
    "name",
    "display_name",
    "desc",
    "short_desc",
    "author",
    "social_link",
    "category",
  ];
  fields.forEach((field) => {
    if (applyTextField(field, preview[field])) applied += 1;
  });
  if (applyTags(preview.tags)) applied += 1;
  return applied;
}

function errorMessage(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

function metadataErrorMessage(error: unknown): string {
  const rawMessage = errorMessage(error, "仓库信息拉取失败");
  const retrySeconds = rawMessage.match(/(\d+)\s+seconds?/i)?.[1];
  if (/rate limit|too many requests/i.test(rawMessage)) {
    return retrySeconds
      ? `自动填充请求过于频繁，请 ${retrySeconds} 秒后再试`
      : "自动填充请求过于频繁，请稍后再试";
  }
  return rawMessage;
}

async function fetchMetadataFromRepo(strict = false) {
  const repo = formData.repo.trim();
  if (!repo) {
    message.warning("请先填写 Git 仓库地址");
    return;
  }
  if (!isSupportedGitRepoUrl(repo)) {
    message.warning(
      "请输入受支持平台（GitHub / GitLab / Gitee / AtomGit / Gitea）的 HTTPS 仓库地址",
    );
    return;
  }
  if (!currentUser.value) {
    message.warning("请先登录后再读取仓库信息");
    return;
  }
  if (!siteConfig.value.market?.submissions_enabled) {
    message.warning("当前站点已暂停插件提交");
    return;
  }

  const requestId = metadataRequestId + 1;
  metadataRequestId = requestId;
  metadataLoading.value = true;
  metadataStatus.type = "";
  metadataStatus.text = "";
  try {
    const preview = selectedDelegatedGrant.value
      ? await store.fetchPluginSubmissionMetadata(
          repo,
          formData.repository_id,
          strict,
          selectedDelegatedGrant.value.owner_user_id,
        )
      : await store.fetchPluginSubmissionMetadata(repo, formData.repository_id, strict);
    if (requestId !== metadataRequestId || repo !== formData.repo.trim()) return;
    const applied = applyMetadataPreview(preview);
    lastPreviewRepo.value = repo;
    metadataStatus.type = applied > 0 ? "success" : "warning";
    metadataStatus.text =
      strict && applied > 0
        ? "已从元数据一键导入插件信息，确认后即可提交"
        : applied > 0
          ? `已从元数据填充 ${applied} 项，缺失字段留空，可手动调整`
          : "元数据中没有可填充的新字段，缺失字段保持为空";
  } catch (error) {
    if (requestId !== metadataRequestId) return;
    const code = (error as { code?: string }).code;
    if (code === "oauth_binding_required") oauthBindingBlocked.value = true;
    if (isProviderAuthErrorCode(code)) needsProviderConnection.value = true;
    metadataStatus.type = "error";
    metadataStatus.text = metadataErrorMessage(error);
    message.error(metadataStatus.text);
  } finally {
    if (requestId === metadataRequestId) metadataLoading.value = false;
  }
}

function submissionMessage(result: Record<string, unknown>): string {
  if (result.cdn_enabled === true) {
    return result.cdn_whitelist === true
      ? "已提交 CDN 白名单发布配置"
      : result.status === "listed"
        ? "插件已上架，CDN 发布配置已提交"
        : "插件已提交，CDN 发布按当前审查模式处理";
  }
  return result.status === "listed" ? "插件已上架" : "插件已提交，按当前审查模式处理";
}

const handleSubmit = async () => {
  if (!canSubmitGit.value || !formRef.value || submitting.value) return;
  if (!siteConfig.value.market?.submissions_enabled) {
    message.warning("当前站点已暂停插件提交");
    return;
  }
  submitting.value = true;
  try {
    await formRef.value.validate();
    const payload: Record<string, unknown> = { ...formData };
    if (selectedDelegatedGrant.value) {
      payload.owner_user_id = selectedDelegatedGrant.value.owner_user_id;
      delete payload.cdn_whitelist;
    } else if (!isAdminUser.value || !formData.cdn_enabled) {
      delete payload.cdn_whitelist;
    }
    const result = await store.submitPlugin(payload);
    message.success(submissionMessage(result));
    router.push("/");
  } catch (error) {
    const code = (error as { code?: string } | undefined)?.code;
    if (code === "oauth_binding_required") oauthBindingBlocked.value = true;
    if (isProviderAuthErrorCode(code)) needsProviderConnection.value = true;
    message.error(Array.isArray(error) ? "请完善必填信息" : errorMessage(error, "提交失败"));
  } finally {
    submitting.value = false;
  }
};
</script>

<style scoped>
.repository-section {
  width: 100%;
  min-width: 0;
}

.owner-scope-field {
  width: 100%;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.delegated-submit-hint {
  margin: 0;
}

.repository-picker {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
}

.platform-switcher-btn {
  font-weight: 500;
}

.platform-switcher-caret {
  margin-left: 4px;
  opacity: 0.72;
}

.form-title-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 8px;
}

.cdn-panel {
  width: 100%;
  padding: 14px 16px;
  background: color-mix(in srgb, var(--bg-hover) 72%, var(--bg-card));
  border: 1px solid var(--border-base);
  border-radius: 8px;
}

.cdn-controls {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px 18px;
}

.cdn-switch-item {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.cdn-label {
  color: var(--text-primary);
  font-size: 13px;
  font-weight: 600;
}

.cdn-state {
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  font-size: 11.5px;
  font-weight: 500;
  line-height: 1.35;
  white-space: nowrap;
  border-radius: 999px;
  border: 1px solid var(--border-base);
}

.cdn-state--on {
  color: var(--success-color);
  background: color-mix(in srgb, var(--success-color) 10%, transparent);
  border-color: color-mix(in srgb, var(--success-color) 32%, transparent);
}

.cdn-state--whitelist {
  color: var(--primary-color);
  background: var(--primary-light);
  border-color: color-mix(in srgb, var(--primary-color) 32%, transparent);
}

.cdn-state--off {
  color: var(--text-tertiary);
  background: var(--bg-card);
}

.cdn-note {
  margin: 8px 0 0;
  color: var(--text-tertiary);
  font-size: 12.5px;
  line-height: 1.6;
  overflow-wrap: anywhere;
}

.batch-import-body {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.batch-import-intro {
  margin: 0;
  font-size: 13px;
  line-height: 1.6;
  color: var(--text-secondary);
}

.batch-import-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
}

.batch-import-toolbar-left {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}

.batch-import-count {
  font-size: 12px;
  color: var(--text-tertiary);
}

.batch-repo-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  max-height: 320px;
  overflow-y: auto;
  padding-right: 4px;
}

.batch-repo-item {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 10px 12px;
  border-radius: 10px;
  border: 1px solid var(--border-base);
  background: var(--bg-base);
}

.batch-repo-item.is-selected {
  border-color: var(--primary-color, #2080f0);
}

.batch-repo-info {
  flex: 1;
  min-width: 0;
}

.batch-repo-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}

.batch-repo-name {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
  overflow-wrap: anywhere;
}

.batch-repo-preview,
.batch-repo-desc,
.batch-repo-error {
  margin: 4px 0 0;
  font-size: 12px;
  line-height: 1.5;
  overflow-wrap: anywhere;
}

.batch-repo-preview,
.batch-repo-desc {
  color: var(--text-secondary);
}

.batch-repo-error {
  color: var(--error-color);
}

.batch-import-options {
  margin-top: 4px;
}

.batch-import-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
}

.repository-hint,
.repository-url {
  display: block;
  margin: 10px 0 0;
  color: var(--text-secondary);
  font-size: 12px;
  overflow-wrap: anywhere;
}

.connect-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.restricted-orgs-alert {
  margin-top: 10px;
}

.connect-github {
  margin-top: 8px;
}

.submit-plugin-page {
  min-height: 100vh;
  background: var(--bg-base);
}

.page-header {
  background: var(--bg-header);
  backdrop-filter: blur(18px);
  border-bottom: 1px solid var(--border-base);
}

.header-content {
  max-width: 1180px;
  margin: 0 auto;
  padding: 18px 20px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
}

.header-left,
.header-right {
  display: flex;
  align-items: center;
  gap: 12px;
}

.header-left h1 {
  margin: 0;
  font-size: 22px;
  color: var(--text-primary);
}

.header-left p {
  margin: 4px 0 0;
  color: var(--text-tertiary);
  font-size: 14px;
}

.submit-content {
  max-width: 1180px;
  margin: 0 auto;
  padding: 32px 20px;
  display: grid;
  grid-template-columns: 340px minmax(0, 1fr);
  gap: 24px;
}

.info-panel,
.form-card {
  background: var(--bg-card);
  border: 1px solid var(--border-base);
  box-shadow: var(--shadow-sm);
}

.info-panel h2,
.form-title h2 {
  margin: 0;
  color: var(--text-primary);
}

.info-panel p,
.info-panel li {
  color: var(--text-secondary);
  line-height: 1.7;
}

.info-panel ul {
  margin: 16px 0 0;
  padding-left: 18px;
}

.rule-tip {
  margin: 14px 0 0;
}

.form-title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.form-actions {
  display: flex;
  justify-content: flex-end;
  gap: 12px;
}

.metadata-feedback {
  margin: 8px 0 0;
  font-size: 13px;
  line-height: 1.5;
}

.metadata-feedback.is-success {
  color: var(--success-color);
}

.metadata-feedback.is-warning {
  color: var(--warning-color);
}

.metadata-feedback.is-error {
  color: var(--error-color);
}

@media (max-width: 860px) {
  .submit-content {
    grid-template-columns: 1fr;
  }
}

@media (max-width: 560px) {
  .header-content {
    align-items: flex-start;
    flex-direction: column;
  }

  .header-right {
    width: 100%;
    justify-content: space-between;
  }

  .submit-content {
    padding: 20px 14px;
  }

  :deep(.n-input-group) {
    display: grid;
    grid-template-columns: 1fr;
  }

  :deep(.n-input-group .n-button) {
    width: 100%;
  }
}
.mode-alert {
  margin-bottom: 12px;
}

.zip-submission-result {
  margin-top: 12px;
}

.zip-submission-links {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  margin-top: 12px;
}
</style>
