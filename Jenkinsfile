pipeline {
    agent any

    options {
        timestamps()
        disableConcurrentBuilds()
        buildDiscarder(logRotator(numToKeepStr: '10'))
    }

    environment {
        IMAGE_NAME = 'labtrack'
        IMAGE_TAG  = "${env.BUILD_NUMBER}"
        VENV       = '.venv'
    }

    stages {
        stage('Checkout') {
            steps { checkout scm }
        }

        stage('Setup Python & Dependencies') {
            steps {
                bat '''
                python -m venv %VENV%
                %VENV%\\Scripts\\python -m pip install --upgrade pip
                %VENV%\\Scripts\\pip install -r requirements-dev.txt
                '''
            }
        }

        stage('Unit & Integration Tests') {
            steps {
                bat '''
                if not exist reports mkdir reports
                %VENV%\\Scripts\\python -m pytest --junitxml=reports\\junit.xml --cov=app --cov-report=xml:coverage.xml
                '''
            }
            post { always { junit allowEmptyResults: true, testResults: 'reports/junit.xml' } }
        }

        stage('SonarQube Scan') {
            steps {
                // 'sonarqube' = server name in Manage Jenkins > System > SonarQube servers
                withSonarQubeEnv('sonarqube') { bat 'sonar-scanner' }
            }
        }

        stage('Quality Gate') {
            steps {
                // Needs a webhook in SonarQube: http://<jenkins>/sonarqube-webhook/
                timeout(time: 5, unit: 'MINUTES') { waitForQualityGate abortPipeline: true }
            }
        }

        stage('Trivy Filesystem Scan') {
            steps {
                // Start with --exit-code 0 (report only); switch to 1 to fail on findings.
                bat 'trivy fs --scanners vuln,secret --severity HIGH,CRITICAL --exit-code 0 .'
            }
        }

        stage('Build & Tag Docker Image') {
            steps {
                bat 'docker build -t %IMAGE_NAME%:%IMAGE_TAG% -t %IMAGE_NAME%:latest .'
            }
        }

        stage('Trivy Image Scan') {
            steps {
                bat 'trivy image --severity HIGH,CRITICAL --exit-code 0 %IMAGE_NAME%:%IMAGE_TAG%'
            }
        }

        stage('Deploy to Kubernetes (Minikube)') {
            steps {
                bat '''
                minikube image load %IMAGE_NAME%:%IMAGE_TAG%
                kubectl apply -f k8s/
                kubectl set image deployment/labtrack labtrack=%IMAGE_NAME%:%IMAGE_TAG%
                kubectl rollout status deployment/labtrack --timeout=120s
                '''
            }
        }
    }

    post {
        success { echo "LabTrack build ${env.BUILD_NUMBER} deployed." }
        failure { echo 'Pipeline failed; check the stage logs above.' }
    }
}