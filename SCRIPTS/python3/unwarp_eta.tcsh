#!/bin/tcsh -f

#Simple Usage
if ( $#argv != 2 ) then
	echo "${0}: <param file> <weight file>" 
	exit
endif

#Make sure we have the necessary tools
if ( $?FSLDIR == 0 || $?RELEASE == 0 ) then
	echo "FSLDIR and RELEASE need to be set. Exiting...
	exit 1
endif

#Check to see that both inputs exist
foreach input ( $argv[1] $argv[2] )
	if ( ! -e $input ) then
		echo "Cannot find input file at ${input}. Exiting..."
		exit 1
	endif
end

#Get location of input images
source $argv[1]

#set echo
#Extract echo spacing
set dwell = `cat $argv[2] | awk '/Echo Spacing/{printf("%.7f", $NF/1000);}'`

#Use scratch directory if user wants
if ( $?scratch == 1 ) then
	set imgdir = $scratch/$argv[1]:r
	if ( ! -d $imgdir ) mkdir $scratch/$argv[1]:r
	if ($status) exit $status
else
	set imgdir = $cwd
endif

#Override default FSL output type to appease nifti_4dfp
setenv FSLOUTPUTTYPE NIFTI

# convert estimated field map 4dfp->nifti
$RELEASE/nifti_4dfp -n $phase $phase		>> /dev/null
if ($status) exit $status

#Shift median of field map to 0
set median = `$FSLDIR/bin/fslstats $phase -k $mask -P 50`
$FSLDIR/bin/fslmaths $phase -sub $median $imgdir/est_phase

#Undistort EPI with new field map
$FSLDIR/bin/fugue --loadfmap=$imgdir/est_phase --dwell=$dwell --in=$epi -u $imgdir/epi_unwarped --mask=$mask --unwarpdir=$dir

#Convert NIFTI to 4dfp
$RELEASE/nifti_4dfp -4 $imgdir/epi_unwarped $imgdir/epi_unwarped -N		>> /dev/null

#Copy over initial t4 file
/bin/cp $t4 epi_unwarped_to_t2_t4

#Register the unwarped epi to the t2
$RELEASE/imgreg_4dfp $t2 ${t2}_mskt $imgdir/epi_unwarped none epi_unwarped_to_t2_t4 8195 >! epi_unwarped_to_t2.log

#Extract eta from the imgreg_4dfp log
set eta = `awk '/eta,q/{print $2}' epi_unwarped_to_t2.log | tail -1`

#If weight file has an eta, remove it; append current value to the end
sed '/Eta:/d'		$argv[2] >! temp$$
/bin/mv temp$$		$argv[2]
echo "Eta: $eta"     >> $argv[2]
#cat			$argv[2]
