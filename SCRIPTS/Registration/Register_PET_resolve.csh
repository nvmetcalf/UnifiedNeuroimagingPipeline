#!/bin/csh

if($#argv != 2) then
	echo "SCRIPT: $0 : 00000 : incorrect number of arguments"
	exit 1
endif

if(! -e $1) then
	echo "SCRIPT: $0 : 00001 : $1 does not exist"
	exit 1
endif

if(! -e $2) then
	echo "SCRIPT: $0 : 00002 : $2 does not exist"
	exit 1
endif

source $1
source $2

set SubjectHome = $cwd

if($?PET_FinalResolution) then
	set PET_FinalResolution = 1
endif

if(! $?MaximumRegDisplacement) then
	set MaximumRegDisplacement = 0
endif

if($PET_FinalResolution == 0) then
	set FinalResTrailer = ""
else
	set FinalResTrailer = _${PET_FinalResolution}${PET_FinalResolution}${PET_FinalResolution}
endif

if(! -e Anatomical/Volume) mkdir -p Anatomical/Volume

set Costs = (corratio normmi mutualinfo normcorr leastsq)

echo "Computing average PET modalities..."
cd PET/Volume
	#register within modality images together and average
	#register each average to the T1 via some registration chain set in the params file
	#register each scan within a modality to itself and average
	foreach Modality(FDG H2O CO O2 PIB TAU FBX)
		#get a list of all the files in this modality
		set Files = (`ls ${Modality}_*_sum_deco.nii.gz`)

		echo "Found Images for ${Modality}:" $Files
		if($#Files == 0) then
			continue
		endif

		rm -r ${SubjectHome}/Anatomical/Volume/${Modality}
		mkdir ${SubjectHome}/Anatomical/Volume/${Modality}
		if($#Files > 1) then
			#register them all to the first one in the list
			@ i = 2
			while($i <= $#Files)
				flirt -in $Files[$i] -ref $Files[1] -out $Files[$i]:r:r"_reg.nii.gz" -dof 6 #-interp nearestneighbour
				if($status) exit 1

				@ i++
			end

			#take the within modality registratio target and everything registered to it and stack them.
			fslmerge -t temp $Files[1] `ls ${Modality}_*_sum_deco_reg.nii.gz`
			if($status) exit 1

			fslmaths temp -Tmean Mean_${Modality}
			if($status) exit 1

			fslreorient2std Mean_${Modality} ${SubjectHome}/Anatomical/Volume/${Modality}/${patid}_${Modality}".nii.gz"
			if($status) exit 1

# 			flirt -in ${SubjectHome}/Anatomical/Volume/${Modality}/${patid}_${Modality}".nii.gz" -ref ${SubjectHome}/Anatomical/Volume/${Modality}/${patid}_${Modality}".nii.gz" -out ${SubjectHome}/Anatomical/Volume/${Modality}/${patid}_${Modality}".nii.gz" -applyisoxfm 1
# 			if($status) exit 1
			rm temp.*
		else
			#for consistency copy the averages to anatomical.
			fslreorient2std $Files ${SubjectHome}/Anatomical/Volume/${Modality}/${patid}_${Modality}".nii.gz"
			if($status) exit 1

# 			flirt -in ${SubjectHome}/Anatomical/Volume/${Modality}/${patid}_${Modality}".nii.gz" -ref ${SubjectHome}/Anatomical/Volume/${Modality}/${patid}_${Modality}".nii.gz" -out ${SubjectHome}/Anatomical/Volume/${Modality}/${patid}_${Modality}".nii.gz" -applyisoxfm 1
# 			if($status) exit 1
		endif
	end
cd ../..


echo "Computing registrations for all PET modalities..."
#for each modality that exists, iterate through the registration chain for it, computing them as needed
cd ${SubjectHome}/Anatomical/Volume
foreach Modality(FDG H2O O2 CO PIB TAU FBX)
	if(! -e $Modality) continue

	cd $Modality

		@ CostIndex = 1

		while($CostIndex <= $#Costs)
			if($Modality == "FDG") then
				set PET_RegMethod = $FDG_RegMethod
			else if($Modality == "H2O") then
				set PET_RegMethod = $H2O_RegMethod
			else if($Modality == "CO") then
				set PET_RegMethod = $CO_RegMethod
			else if($Modality == "O2") then
				set PET_RegMethod = $O2_RegMethod
			else if($Modality == "PIB") then
				set PET_RegMethod = $PIB_RegMethod
			else if($Modality == "TAU") then
				set PET_RegMethod = $TAU_RegMethod
			else if($Modality == "FBX") then
				set PET_RegMethod = $FBX_RegMethod
			endif

			if($Costs[$CostIndex] == $PET_RegMethod) then
				break;
			endif

			@ CostIndex++
		end

		if($Modality == "FDG") then
			set RegChain = ($FDG_Target FDG)
		else if($Modality == "H2O") then
			set RegChain = ($H2O_Target H2O)
		else if($Modality == "CO") then
			set RegChain = ($CO_Target CO)
		else if($Modality == "O2") then
			set RegChain = ($O2_Target O2)
		else if($Modality == "PIB") then
			set RegChain = ($PIB_Target PIB)
		else if($Modality == "TAU") then
			set RegChain = ($TAU_Target TAU)
		else if($Modality == "FBX") then
			set RegChain = ($FBX_Target FBX)
		else
			echo "Unknown modality $Modality"
			exit 1
		endif

		
		if($Modality == "FDG") then
			@ SmoothingFWHM = $FDG_Smoothing
			set PET_RegMethod = $FDG_RegMethod
		else if($Modality == "H2O") then
			@ SmoothingFWHM = $H2O_Smoothing
			set PET_RegMethod = $H2O_RegMethod
		else if($Modality == "CO") then
			@ SmoothingFWHM = $CO_Smoothing
			set PET_RegMethod = $CO_RegMethod
		else if($Modality == "O2") then
			@ SmoothingFWHM = $O2_Smoothing
			set PET_RegMethod = $O2_RegMethod
		else if($Modality == "PIB") then
			@ SmoothingFWHM = $PIB_Smoothing
			set PET_RegMethod = $PIB_RegMethod
		else if($Modality == "TAU") then
			@ SmoothingFWHM = $TAU_Smoothing
			set PET_RegMethod = $TAU_RegMethod
		else if($Modality == "FBX") then
			@ SmoothingFWHM = $FBX_Smoothing
			set PET_RegMethod = $FBX_RegMethod
		else
			@ SmoothingFWHM = 3
		endif

		@ i = $#RegChain

		set RegistrationMats = ()
		while($i > 1)
			@ j = $i - 1

			set NextLevel = 0

			set FoundParameters = 0

			#remember these for when we update the params file
			set StartingSmoothinhFWHM = $SmoothingFWHM
			set StartingRegMethod = $PET_RegMethod

			if(! -e ${SubjectHome}/Anatomical/Volume/$RegChain[$j]/${patid}_$RegChain[$j].nii.gz && $?day1_path ) then
				set TargetHome = $day1_path
				set TargetPatid = $day1_path:t
			else
				set TargetHome = $SubjectHome
				set TargetPatid = $patid
			endif
			
			set RegExists = 0
			
			while(! $FoundParameters)
				
				if(! -e ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i]"_to_"${TargetPatid}_$RegChain[$j]".mat") then
				
					#do the forward registration
					set SmoothingSigma = `echo $SmoothingFWHM | awk '{print($1/2.3548);}'`

					#smooth the image to help with registration
					fslmaths ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i] -kernel gauss $SmoothingSigma -fmean ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i]"_sm"${SmoothingFWHM}
					if($status) exit 1

					if( ! $?PET_RegMethod) then
						set PET_RegMethod = corratio
					endif

					set Method = "-searchcost $PET_RegMethod -cost $PET_RegMethod"

					if($RegChain[$j] == "FDG") then
						set TargetSmoothingFWHM = $FDG_Smoothing
					else if($RegChain[$j] == "H2O") then
						set TargetSmoothingFWHM = $H2O_Smoothing
					else if($RegChain[$j] == "CO") then
						set TargetSmoothingFWHM = $CO_Smoothing
					else if($RegChain[$j] == "O2") then
						set TargetSmoothingFWHM = $O2_Smoothing
					else if($RegChain[$j] == "PIB") then
						set TargetSmoothingFWHM = $PIB_Smoothing
					else if($RegChain[$j] == "TAU") then
						set TargetSmoothingFWHM = $TAU_Smoothing
					else if($RegChain[$j] == "FBX") then
						set TargetSmoothingFWHM = $FBX_Smoothing
					else
						set TargetSmoothingFWHM = "1"
					endif
					
					set TargetSmoothingSigma = `echo $SmoothingFWHM | awk '{print($1/2.3548);}'`

					if(! -e ${TargetHome}/Anatomical/Volume/$RegChain[$j]/${TargetPatid}_$RegChain[$j]"_sm"${TargetSmoothingFWHM}.nii.gz) then
						fslmaths ${TargetHome}/Anatomical/Volume/$RegChain[$j]/${TargetPatid}_$RegChain[$j] -kernel gauss $TargetSmoothingSigma -fmean ${TargetHome}/Anatomical/Volume/$RegChain[$j]/${TargetPatid}_$RegChain[$j]"_sm"${TargetSmoothingFWHM}
						if($status) exit 1
					endif

					if($MaximumRegDisplacement == 0) then
						set MaximumRegDisplacement = `fslinfo ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i] | grep pixdim | head -3 | awk '{print $2 * 1.5}' | sort -u | tail -1`
					endif
					echo "Maximum Displacement: $MaximumRegDisplacement"

					if(! -e ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i]"_sm"${SmoothingFWHM}_brain.nii.gz) then
						mri_synthstrip -i ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i]"_sm"${SmoothingFWHM}.nii.gz -o ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i]"_sm"${SmoothingFWHM}_brain.nii.gz
						if($status) exit 1
					endif
								
					if(! -e ${TargetHome}/Anatomical/Volume/$RegChain[$j]/${TargetPatid}_$RegChain[$j]"_sm"${TargetSmoothingFWHM}_brain.nii.gz) then
						mri_synthstrip -i ${TargetHome}/Anatomical/Volume/$RegChain[$j]/${TargetPatid}_$RegChain[$j]"_sm"${TargetSmoothingFWHM}.nii.gz -o ${TargetHome}/Anatomical/Volume/$RegChain[$j]/${TargetPatid}_$RegChain[$j]"_sm"${TargetSmoothingFWHM}_brain.nii.gz 
							if($status) exit 1

						mri_synthstrip -i ${TargetHome}/Anatomical/Volume/$RegChain[$j]/${TargetPatid}_$RegChain[$j]"_sm"${TargetSmoothingFWHM}.nii.gz -o ${TargetHome}/Anatomical/Volume/$RegChain[$j]/${TargetPatid}_$RegChain[$j]"_sm"${TargetSmoothingFWHM}_brain.nii.gz
					endif
					
					#try brain extracted and whole image
					foreach image("_sm"${SmoothingFWHM} "_sm"${SmoothingFWHM}_brain )
						
						#create the initial A -> B registration
						if(`echo $image | grep brain` != "") then
							set TargetBrain = ${TargetHome}/Anatomical/Volume/$RegChain[$j]/${TargetPatid}_$RegChain[$j]"_sm"${TargetSmoothingFWHM}_brain.nii.gz
						else
							set TargetBrain = ${TargetHome}/Anatomical/Volume/$RegChain[$j]/${TargetPatid}_$RegChain[$j]"_sm"${TargetSmoothingFWHM}.nii.gz
						endif
						
						flirt -in ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i]${image} -ref $TargetBrain -out ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i]"_to_"${TargetPatid}_$RegChain[$j] -omat ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i]"_to_"${TargetPatid}_$RegChain[$j]".mat" -dof 6 $Method #-coarsesearch 30 -finesearch 9 #-interp nearestneighbour
						if($status) exit 1

						#Create the initial B -> A registration
						flirt -in $TargetBrain -ref ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i]${image} -omat ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${TargetPatid}_$RegChain[$j]"_to_"${patid}_$RegChain[$i]"_rev.mat" -dof 6 $Method #-coarsesearch 30 -finesearch 9 #-interp nearestneighbour
						if($status) exit 1
							
						set Displacement = `$PP_SCRIPTS/Utilities/IsRegStable.csh ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i] ${TargetHome}/Anatomical/Volume/$RegChain[$j]/${TargetPatid}_$RegChain[$j] ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i]"_to_"${TargetPatid}_$RegChain[$j].mat ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${TargetPatid}_$RegChain[$j]"_to_"${patid}_$RegChain[$i]"_rev.mat" 0 50 0`
						decho "2 way registration displacement : $image : $Method : $Displacement" ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i]"_to_"${patid}_$RegChain[$j]_displacement.txt

						if(! `$PP_SCRIPTS/Utilities/IsRegStable.csh ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i] ${TargetHome}/Anatomical/Volume/$RegChain[$j]/${TargetPatid}_$RegChain[$j] ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i]"_to_"${TargetPatid}_$RegChain[$j].mat ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${TargetPatid}_$RegChain[$j]"_to_"${patid}_$RegChain[$i]"_rev.mat" 0 50 0 $MaximumRegDisplacement`) then
							set NextLevel = 1
						else
							set NextLevel = 0
							break
						endif
					end
				else
					set RegExists = 1
				endif

				if($NextLevel) then
					#since the registration failed, see if we can increase the smoothing
					#if not, reset the smoothing and try the next cost function
					if($CostIndex < $#Costs) then
						@ CostIndex++
						decho "Displacement too large. Trying next cost function: $PET_RegMethod"
						set PET_RegMethod = $Costs[$CostIndex]	#progress to the next cost function  with the same current smoothing
					else if($SmoothingFWHM < 8) then
						@ SmoothingFWHM++	#move to the next smoothing level
						@ CostIndex = 1
						decho "Increasing smoothing to $SmoothingFWHM"
					else
						#we have exhausted our search, bail out.
						decho "Unable to find a smoothing and cost function combination from $RegChain[$i] to $RegChain[$j] and $RegChain[$j] to $RegChain[$i]"
						exit 1
					endif
					#remove what we did and try again.
					rm ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i]"_to_"${TargetPatid}_$RegChain[$j]".mat"
					set NextLevel = 0
				else if($RegExists && -e ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i]"_to_"${TargetPatid}_$RegChain[$j]".mat") then
					#combine the already computed modality to target
					
					#build the list of matrices we will need
					set RegistrationMats = ($RegistrationMats ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i]"_to_"${TargetPatid}_$RegChain[$j]".mat")
					set FoundParameters = 1
					
				else
					#we succeeded in a good registration starting registration, update the params file, then resolve the matrices
					set FoundParameters = 1
					decho "Found good registration parameters: $SmoothingFWHM mm and $PET_RegMethod cost. Updating params file."

					cat ${SubjectHome}/$1 | sed 's/set '$RegChain[$i]'_Smoothing = '$StartingSmoothinhFWHM'/set '$RegChain[$i]'_Smoothing = '$SmoothingFWHM'/g' >! temp
					cat temp | sed 's/set '$RegChain[$i]'_RegMethod = '$StartingRegMethod'/set '$RegChain[$i]'_RegMethod = '$PET_RegMethod'/g' >! ${SubjectHome}/$1

					#apply the matrix
					flirt -in ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i] -ref $TargetBrain -out ${patid}_$RegChain[$i]"_to_"${TargetPatid}_$RegChain[$j]".nii.gz" -init ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i]"_to_"${TargetPatid}_$RegChain[$j]".mat" -applyxfm
					if($status) exit 1
					
					if($?SkipResolve) then
						#stack the source and target images
						fslmerge -t $RegChain[$i]_stack.nii.gz ${patid}_$RegChain[$i]"_to_"${TargetPatid}_$RegChain[$j]".nii.gz" $TargetBrain
						if($status) exit 1
						
						#make a temporary binary mask for the target
						fslmaths $TargetBrain -div $TargetBrain temp_target_mask.nii.gz
						if($status) exit 1
						
						$PP_SCRIPTS/Utilities/mat_resolve.csh $RegChain[$i]_stack.nii.gz "none" resolve -no-skip -ignore-json -mask temp_target_mask.nii.gz
						
						#take the fully resolved matrix, combine it with the source -> target best guess to create an answer
						cp ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i]"_to_"${TargetPatid}_$RegChain[$j]".mat" a2b.mat
						if($status) exit 1
						
						convert_xfm -omat ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i]"_to_"${TargetPatid}_$RegChain[$j]"_full_resolve.mat" -concat resolve/$RegChain[$i]_stack_resolve/$RegChain[$i]_stack_full_0_to_$RegChain[$i]_stack_resolved_full.mat a2b.mat
						if($status) exit 1
						
						set Displacement = `$PP_SCRIPTS/Utilities/IsRegStable.csh ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i] ${TargetHome}/Anatomical/Volume/$RegChain[$j]/${TargetPatid}_$RegChain[$j] ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i]"_to_"${TargetPatid}_$RegChain[$j]"_full_resolve.mat" ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${TargetPatid}_$RegChain[$j]"_to_"${patid}_$RegChain[$i]"_rev.mat" 0 50 0`
						
						
						#add a check to see if the mat_resolve made things worse, happens in a small percentage of participants and modalities
						if(`$PP_SCRIPTS/Utilities/IsRegStable.csh ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i] ${TargetHome}/Anatomical/Volume/$RegChain[$j]/${TargetPatid}_$RegChain[$j] ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i]"_to_"${TargetPatid}_$RegChain[$j]_full_resolve.mat ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${TargetPatid}_$RegChain[$j]"_to_"${patid}_$RegChain[$i]"_rev.mat" 0 50 0 $MaximumRegDisplacement`) then
							#the resolve step didn't hurt regarding stability and where things should end up, use this new matrix instead of the previous one
							mv ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i]"_to_"${TargetPatid}_$RegChain[$j]"_full_resolve.mat" ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i]"_to_"${TargetPatid}_$RegChain[$j]".mat"
							#output the improved displacement
							decho "2 way registration displacement : $image : $Method + resolve : $Displacement" ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i]"_to_"${patid}_$RegChain[$j]_displacement.txt
						endif
					endif
					
					#build the list of matrices we will need
					set RegistrationMats = ($RegistrationMats ${SubjectHome}/Anatomical/Volume/$RegChain[$i]/${patid}_$RegChain[$i]"_to_"${TargetPatid}_$RegChain[$j]".mat")
					
					rm a2b.mat temp_target_mask.nii.gz $RegChain[$i]_stack.nii.gz

				endif
			end
			@ i--
		end

		#set the final T1 target to what the day1 target is
		if($?day1_path) then
			set TargetPatid = $day1_path:t
		endif

		if($#RegistrationMats > 1) then
			#create out one step resample matrix from the list
			@ i = 1
			while($i < $#RegistrationMats)
				@ j = $i + 1
				if($i == 1) then
					set AtoB = $RegistrationMats[$i]
				else
					set AtoB = curr_reg.mat
				endif

				set BtoC = $RegistrationMats[$j]
				convert_xfm -omat temp.mat -concat $BtoC $AtoB
				if($status) exit 1

				mv temp.mat curr_reg.mat
				@ i++
			end

			mv curr_reg.mat ${SubjectHome}/Anatomical/Volume/${Modality}/${patid}_${Modality}_to_${TargetPatid}_T1.mat
		endif

		flirt -in ${patid}_${Modality} -ref ${TargetHome}/Anatomical/Volume/T1/${TargetPatid}_T1${FinalResTrailer} -out ${patid}_${Modality}_to_${TargetPatid}_T1${FinalResTrailer} -init ${SubjectHome}/Anatomical/Volume/${Modality}/${patid}_${Modality}_to_${TargetPatid}_T1.mat -applyxfm  #-interp nearestneighbour
		if($status) exit 1
	cd ..

end

exit 0
###############################
