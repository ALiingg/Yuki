import java.io.FileInputStream
import java.util.Properties

plugins {
  alias(libs.plugins.android.application)
  alias(libs.plugins.compose.compiler)
  alias(libs.plugins.kotlin.serialization)
}

val keystorePropsFile = file("${System.getProperty("user.home")}/.yuki-signing/keystore.properties")
val keystoreProps = Properties().apply {
  if (keystorePropsFile.exists()) {
    FileInputStream(keystorePropsFile).use { load(it) }
  }
}

android {
  namespace = "com.mygrok.app"
  compileSdk = 35
  defaultConfig {
    applicationId = "com.mygrok.app"
    minSdk = 26
    targetSdk = 35
    versionCode = 10017
    versionName = "1.0.17"
  }

  signingConfigs {
    val ksPath = System.getenv("YUKI_KEYSTORE_PATH") ?: keystoreProps.getProperty("storeFile")
    val ksPass = System.getenv("YUKI_KEYSTORE_PASSWORD") ?: keystoreProps.getProperty("storePassword")
    val kAlias = System.getenv("YUKI_KEY_ALIAS") ?: keystoreProps.getProperty("keyAlias")
    val kPass = System.getenv("YUKI_KEY_PASSWORD") ?: keystoreProps.getProperty("keyPassword")
    if (!ksPath.isNullOrBlank() && file(ksPath).exists() && !ksPass.isNullOrBlank() && !kAlias.isNullOrBlank() && !kPass.isNullOrBlank()) {
      create("release") {
        storeFile = file(ksPath)
        storePassword = ksPass
        keyAlias = kAlias
        keyPassword = kPass
      }
    }
  }

  buildTypes {
    release {
      isMinifyEnabled = false
      signingConfig = signingConfigs.findByName("release") ?: signingConfigs.getByName("debug")
      proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
    }
  }
  compileOptions {
    sourceCompatibility = JavaVersion.VERSION_17
    targetCompatibility = JavaVersion.VERSION_17
  }
  buildFeatures {
    compose = true
    aidl = false
    buildConfig = true
    shaders = false
  }

  packaging {
    resources {
      excludes += "/META-INF/{AL2.0,LGPL2.1}"
    }
  }
}

dependencies {
  val composeBom = platform(libs.androidx.compose.bom)
  implementation(composeBom)
  androidTestImplementation(composeBom)

  implementation(libs.androidx.core.ktx)
  implementation(libs.androidx.lifecycle.runtime.ktx)
  implementation(libs.androidx.activity.compose)
  implementation(libs.androidx.lifecycle.runtime.compose)
  implementation(libs.androidx.lifecycle.viewmodel.compose)

  implementation(libs.androidx.compose.ui)
  implementation(libs.androidx.compose.ui.tooling.preview)
  implementation(libs.androidx.compose.material3)
  implementation(libs.androidx.compose.material.icons)

  implementation(libs.okhttp)
  implementation(libs.kotlinx.serialization.json)
  implementation(libs.coil.compose)
  implementation(libs.androidx.work.runtime.ktx)

  debugImplementation(libs.androidx.compose.ui.tooling)
  debugImplementation(libs.androidx.compose.ui.test.manifest)

  testImplementation(libs.junit)
  testImplementation(libs.kotlinx.coroutines.test)
  androidTestImplementation(libs.androidx.compose.ui.test.junit4)
  androidTestImplementation(libs.androidx.test.core)
  androidTestImplementation(libs.androidx.test.ext.junit)
  androidTestImplementation(libs.androidx.test.runner)
  androidTestImplementation(libs.androidx.test.espresso.core)
}







